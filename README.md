<p align="center"><img src="img/logo.png" alt="" width="160"></p>

# hddfancontrol web UI

[![Latest release](https://img.shields.io/github/v/release/anto294/hddfancontrol_webui?label=release&color=2dd4bf)](https://github.com/anto294/hddfancontrol_webui/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/anto294/hddfancontrol_webui/total?color=2dd4bf)](https://github.com/anto294/hddfancontrol_webui/releases)
[![Docker pulls](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fanto294%2Fhddfancontrol_webui%2Fbadges%2Fpulls.json)](https://github.com/anto294/hddfancontrol_webui/pkgs/container/hddfancontrol_webui)
[![License: GPL v3+](https://img.shields.io/github/license/anto294/hddfancontrol_webui?color=blue)](LICENSE)
[![Platform: Linux](https://img.shields.io/badge/platform-Linux-informational?logo=linux&logoColor=white)](#installation)
[![Build](https://github.com/anto294/hddfancontrol_webui/actions/workflows/build.yml/badge.svg)](https://github.com/anto294/hddfancontrol_webui/actions/workflows/build.yml)
[![Test](https://github.com/anto294/hddfancontrol_webui/actions/workflows/test.yml/badge.svg)](https://github.com/anto294/hddfancontrol_webui/actions/workflows/test.yml)
[![Lint](https://github.com/anto294/hddfancontrol_webui/actions/workflows/lint.yml/badge.svg)](https://github.com/anto294/hddfancontrol_webui/actions/workflows/lint.yml)
[![GitHub stars](https://img.shields.io/github/stars/anto294/hddfancontrol_webui?style=social)](https://github.com/anto294/hddfancontrol_webui)

**Website:** [drsprojects.app/hddfancontrol](https://drsprojects.app/hddfancontrol/) · **Docs:** [docs.drsprojects.app/hddfancontrol](https://docs.drsprojects.app/hddfancontrol/)

Control the case fans of a NAS or a home server from the temperature of its hard drives, and spin the drives down when they are idle, from a web page. Built around [hddfancontrol](https://github.com/desbma/hddfancontrol) by desbma and [hd-idle](https://github.com/adelolmo/hd-idle) by adelolmo, for **any Linux system**: TrueNAS SCALE, Proxmox VE, Unraid, OpenMediaVault, Debian, Ubuntu, Fedora, Arch… As a Docker image or as a systemd service, on x86_64 and arm64.

<sub>If the web UI is useful to you, a ⭐ on the repository helps others find it. Thank you!</sub>

> [!NOTE]
> The drive temperatures come from [hddfancontrol](https://github.com/desbma/hddfancontrol) by desbma, which measures the drives without waking them. This project runs it and hd-idle, keeps them running, drives the fans from what it measures (curve and auto modes, fan groups, limits per drive), and adds the web UI, manual control, the history, SMART data and alerts. It is not an official desbma project.

<p align="center"><img src="img/screenshots/overview.png" alt="Overview: hottest drive, bay map, drive temperatures and fans"></p>

## Quick start

With Docker Compose (for TrueNAS SCALE, Proxmox VE and the others, see [Installation](#installation)):

```bash
mkdir hddfancontrol && cd hddfancontrol
curl -fsSLO https://raw.githubusercontent.com/anto294/hddfancontrol_webui/main/docker-compose.yml
docker compose up -d && sleep 10
docker compose logs | grep 'FIRST SETUP' | tail -n 1
```

Open `https://<host>:28462` (the certificate is self-signed: accept it once), type the setup code from the last command, choose a username and a password, and follow the guided setup.

## Contents

- [Quick start](#quick-start)
- [What you can do with it](#what-you-can-do-with-it)
- [Requirements](#requirements)
  - [Tested hardware](#tested-hardware)
- [Installation](#installation)
- [First setup](#first-setup)
- [Fan control modes](#fan-control-modes)
  - [Safety rules](#safety-rules)
- [Spin-down](#spin-down)
- [History, SMART data and names](#history-smart-data-and-names)
- [On a phone](#on-a-phone)
- [Prometheus and Grafana](#prometheus-and-grafana)
- [Alerts](#alerts)
  - [Schedules](#schedules)
- [Security](#security)
  - [Two-factor login](#two-factor-login)
  - [HTTPS](#https)
  - [Behind a reverse proxy](#behind-a-reverse-proxy)
- [Environment variables](#environment-variables)
- [Resource use](#resource-use)
- [Troubleshooting](#troubleshooting)
- [How it works](#how-it-works)
- [Contributing](#contributing)
- [Support the project](#support-the-project)
- [Credits and license](#credits-and-license)

## What you can do with it

- **Quiet fans, cool drives.** The fans follow the hottest drive, along a curve or in the auto mode, which keeps the drives at a target temperature with as little fan speed as it can. Each fan can follow its own drives, and each drive can have its own limits.
- **Safety first.** A drive at its maximum, temperatures that stop coming in, or an error in fan control put the fans at full speed. When the web UI stops, every fan gets its previous setting back.
- **Easy setup.** A guided setup asks one question at a time. Manual control and an **Identify** button show which fan is which, and the PWM test finds the speed at which each fan starts and stops.
- **Watch the drives.** SMART health, scheduled self-tests, what each drive is (NAS or desktop, CMR or SMR, how it is connected), and a map of the bays of the case with the drives in them.
- **Know when something is wrong.** A hot drive, a stopped or worn fan, a SMART problem: a banner, a log line and, if you want, a message on your phone through ntfy, Gotify or a webhook.

Also: spin-down of idle drives with hd-idle (reading their temperature and their SMART data wakes none of them), history charts from one hour to a year, names for fans and drives, settings backup, a two-factor login, Prometheus metrics, a light and a dark theme, a phone layout, and eleven languages (English, Italian, Spanish, French, German, Brazilian Portuguese, Russian, Japanese, Chinese, Hindi, Arabic).

<table>
  <tr>
    <td><img src="img/screenshots/drives.png" alt="Drives tab: SMART cards"></td>
    <td><img src="img/screenshots/history.png" alt="History tab: temperatures and fan speeds over a week"></td>
  </tr>
  <tr>
    <td><img src="img/screenshots/fans.png" alt="Fans tab: PWM outputs with their names and speeds"></td>
    <td align="center"><img src="img/screenshots/phone.png" alt="The overview on a phone" width="220"></td>
  </tr>
</table>

## Requirements

- A motherboard whose fan headers are PWM-controlled through a Linux hwmon driver (`nct6775`, `it87`, …). Most consumer and many server boards work; if a BIOS fan mode exists, the fans must not be locked at full speed.
- **Linux on the machine that has the fans and the drives**, x86_64 or arm64. The web UI must run on that host (or in a privileged container on it): a virtual machine does not see the fan chip, and an unprivileged LXC container cannot write it.
- **Docker:** any host with Docker. TrueNAS SCALE 24.10 or later runs it as a Custom App, Unraid as a container.
- **Bare metal:** Linux with systemd and Python 3.11 or later (Debian 12, Ubuntu 24.04, Proxmox VE 8, OpenMediaVault 7, Fedora, Arch, …; on RHEL 9, Rocky and Alma install `python3.12`, on Ubuntu 22.04 `python3.11-venv`), plus `smartmontools` and `hdparm`.

### Tested hardware

| Fan chip (module) | Motherboard | System | Result |
|---|---|---|---|
| nct6798 (`nct6775`) | ASRock B550M PG Riptide | TrueNAS SCALE, Docker | Works |

Tried it on other hardware? Please send a [hardware report](https://github.com/anto294/hddfancontrol_webui/issues/new?template=hardware_report.yml), whether it works or not. Your fans, sensors or server are not supported? Open a [hardware support request](https://github.com/anto294/hddfancontrol_webui/issues/new?template=hardware_support.yml): it guides you through what to send.

## Installation

| System | How |
|---|---|
| TrueNAS SCALE | [Custom App](#truenas-scale) (Docker): TrueNAS does not let you install packages on the host |
| Proxmox VE | [Bare metal](#bare-metal) on the Proxmox host, or [Docker](#docker-compose) installed on the host. Not in a VM, nor in an unprivileged LXC container |
| Unraid | [Docker](#docker-compose): a container with **Privileged** on, the port 28462 and three paths: `/config` on `appdata`, `/dev` and `/lib/modules` on the same folders of the host, read only. Its **WebUI** entry and its icon come with the image |
| OpenMediaVault | [Docker](#docker-compose) (the compose plugin) or [bare metal](#bare-metal) |
| Debian, Ubuntu, Fedora, Arch, … | [Bare metal](#bare-metal) or [Docker](#docker-compose) |

Only one program can drive a fan. If something else sets the speed of the same fans, turn it off first (on bare metal the installer names the services of this kind that run): `fancontrol` of lm-sensors (`sudo systemctl disable --now fancontrol`), another hddfancontrol, or the plugin Dynamix System Autofan on Unraid.

### TrueNAS SCALE

1. Create a dataset for the settings, for example `apps/hddfancontrol`. If your hard drives have to spin down, create it on a pool of SSDs (see [Spin-down](#spin-down)).
2. Go to **Apps → Discover Apps → ⋮ → Install via YAML**, name the app `hddfancontrol`, and paste [docker-compose.yml](docker-compose.yml) with the `./config` volume changed to your dataset (`/mnt/tank/apps/hddfancontrol:/config`).
3. Press **Web UI** on the card of the app, or open `https://<truenas>:28462`, and accept the self-signed certificate. The first visit asks for the **setup code**, which is in the logs of the app (**Apps → hddfancontrol → Logs**, the last line with `FIRST SETUP`), then for a username and a password.

Keep the `stop_grace_period: 60s` of the example. When the app stops, the web UI first gives the fans back to the chip, then stops the daemons and its web server, and that can take longer than Docker's default of 10 seconds. If your app was installed from an older YAML without it, go to **Apps → hddfancontrol → Edit**, add the line under `init: false`, and save.

The `x-portals` part at the end of the example makes the **Web UI** button. TrueNAS reads it only when an app is created, not when you edit its YAML. For the button in an app that you already have, copy its YAML, delete the app, and install it again with the YAML and that part: the settings stay in your dataset.

If the web UI says it cannot load a kernel module (for example `nct6775`), TrueNAS has the module but the container cannot load it. Load it on the host once:

1. **System → Advanced Settings → Init/Shutdown Scripts → Add**
2. Type **Command**, Command `modprobe nct6775`, When **Post Init**, then **Save**.
3. Run `sudo modprobe nct6775` once in **System → Shell** (or reboot), and press **Scan again** in the web UI.

### Docker Compose

```bash
mkdir hddfancontrol && cd hddfancontrol
curl -fsSLO https://raw.githubusercontent.com/anto294/hddfancontrol_webui/main/docker-compose.yml
docker compose up -d && sleep 10
docker compose logs | grep 'FIRST SETUP' | tail -n 1   # the setup code the first visit asks for
```

The image is `ghcr.io/anto294/hddfancontrol_webui`, with these tags:

| Tag | What it is |
|---|---|
| `latest` | The latest stable release. **Use this one** |
| `X.Y` | The latest release of a minor version, with its fixes (`0.10` follows `v0.10.1`, `v0.10.2`…) |
| `vX.Y.Z` | One release, never moved: to pin a version |
| `edge` | The `main` branch, built at every change: the next release before it is out |
| `experimental` | The [`experimental`](https://github.com/anto294/hddfancontrol_webui/tree/experimental) branch, `edge` plus hardware under test (such as the [server fans through a BMC](docs/bmc.md)). Checked like `main`, but for testers, not for everyday use |

Every image is built for `linux/amd64` and `linux/arm64`, with a provenance attestation (how and from which commit it was built) and its list of packages (SBOM). The version shows at the bottom of the web UI (`edge-<commit>` and `experimental-<commit>` for the branches).

The container runs privileged, because it writes the PWM files of `/sys` and sends ATA commands to the drives. Without `privileged`, Docker mounts `/sys` read only: the web UI then shows a warning, works read only, and starts neither hddfancontrol nor hd-idle. The root file system can be read only, since everything the app keeps is in `/config`.

### Bare metal

Download `hddfancontrol-webui-<version>-linux-<arch>.tar.gz` from the [latest release](https://github.com/anto294/hddfancontrol_webui/releases/latest) (`amd64` or `arm64`), then:

```bash
tar xzf hddfancontrol-webui-*-linux-amd64.tar.gz
cd hddfancontrol-webui-*-linux-amd64
sudo ./install.sh && sleep 10
sudo journalctl -u hddfancontrol-webui | grep 'FIRST SETUP' | tail -n 1   # the setup code the first visit asks for
```

To check first that the tarball was built by this repository's release workflow from the tagged source (with the [GitHub CLI](https://cli.github.com/)):

```bash
gh attestation verify hddfancontrol-webui-*-linux-amd64.tar.gz --repo anto294/hddfancontrol_webui
```

The tarball carries static builds of hddfancontrol 2, hd-idle and sdparm, so the version of your distribution does not matter (Debian still ships hddfancontrol 1, whose options differ), and the Python packages it needs (aiohttp and its dependencies, checked against their hashes): the install downloads nothing. `install.sh` puts everything in `/opt/hddfancontrol-webui`, the settings in `/etc/hddfancontrol-webui/env`, the data in `/var/lib/hddfancontrol-webui`, and starts the `hddfancontrol-webui` service. Run it again from a newer tarball to update. An upgrade of the distribution that brings a newer Python needs nothing, unless it removes the one that `install.sh` took (`python3.11` on Ubuntu 22.04): then run `install.sh` again, as after any upgrade with an install of 0.17.0 or older, which no longer starts.

- Logs: `journalctl -u hddfancontrol-webui`
- If the page does not open from another computer, a firewall keeps it out. With firewalld (Fedora Server, RHEL, Rocky, Alma, openSUSE): `sudo firewall-cmd --permanent --add-port=28462/tcp && sudo firewall-cmd --reload`
- Remove, keeping settings, history and the `hddfancontrol-webui` user that owns the login data: `sudo ./install.sh --uninstall`
- Remove everything, the user too: `sudo ./install.sh --purge`

On bare metal, `sensors-detect --auto` does not run at start, because on a real host it can change `/etc/modules`. Run `sudo sensors-detect` once instead, or set `LOAD_SENSOR_MODULES=true` in `/etc/hddfancontrol-webui/env` and restart the service. Do that also when `sensors-detect` names no driver for the fan chip: it does not know those of many ASUS, ASRock and MSI motherboards, and the web UI loads their drivers all the same. **On a Gigabyte motherboard do not run `sensors-detect`**: it can block the second fan chip (see [Troubleshooting](#troubleshooting)). Load the driver with `sudo modprobe it87` instead, and write `it87` in `/etc/modules-load.d/it87.conf` to have it at every boot.

## First setup

On the first start, with no drive and no fan chosen, the web UI opens the **guided setup**: follow it and you are done. You can open it again from the header at any time.

**Choose only fans that cool the drives.** Leave out the fan of the processor or of a graphics card, and any pump: the PWM test would stop them, and then their speed would follow the drives, not what they cool.

To set things up by hand instead:

1. **Security:** the first visit asks for the setup code of the container's log and creates the username and password (or set `WEBUI_USERNAME` and `WEBUI_PASSWORD`). Change them later in the **Security** tab, where you can also turn on the [two-factor login](#two-factor-login).
2. **Drives:** in **Settings**, tick the drives that the fans have to follow (**Monitored**, for their SMART data, goes with it), and **Save and apply**: from now on they are measured, and go to sleep after 10 minutes without use, unless you set **Spin down after** to 0. The list has the drives alone, not the arrays (mdadm) nor the volumes (LVM, LUKS) made of them. Tick one on USB only if it gives its temperature: a memory stick and many enclosures do not, and hddfancontrol does not start with such a drive.
3. **Fans:** check that the **Fans** tab lists your fan chip and its PWM outputs. If it does not, see [Troubleshooting](#troubleshooting).
4. **PWM test:** in **PWM test**, tick the fans that cool the drives and start the test. Each fan stops and starts several times, for a few minutes per fan; then **Use these values in the settings** copies what the test found. Warm drives do not stop it, whatever their maximum is. But if one of step 2 reaches 65 °C (80 °C for an NVMe drive), or the temperatures stop coming in, the test stops and the fans go back under control. The test of one fan never lasts more than 10 minutes.
5. **Settings:** tick the fans, choose a mode and its temperatures, and **Save and apply**. A fan that you did not test gets a start of 200 and a stop of 110, which are safe for nearly every fan.

## Fan control modes

| Mode | What drives the fans | You set |
|---|---|---|
| **Curve** | The web UI: minimum speed up to the minimum temperature, full speed from the maximum, in proportion in between | Minimum and maximum temperature, minimum speed |
| **Auto** | The web UI keeps the hottest drive near a target with as little speed as it needs, and adapts to load, season and case by itself | Target and maximum temperature, minimum speed |
| **Manual** | You, with a slider per PWM output, until you go back or the container restarts | — |

In every mode hddfancontrol only measures: it reads the drive temperatures without waking sleeping drives, and the web UI writes the PWM files.

- **Curve:** the same curve as hddfancontrol, with a margin so that the fans do not keep speeding up and slowing down: a drive asks for more speed as soon as it warms up, but for less only once it is 2 °C cooler, and a fan slows down by at most 10 % per check. With **Samples averaged** (`AVERAGE`) above 1 it goes by the average of the last samples of each drive.
- **Auto:** a PI controller (feedback control, not machine learning). It speeds up at once when the drives warm up, and slows down at most 10 % per check, so a short dip does not stop the fans.
- **Fan groups:** in **Settings**, each fan can follow only some drives; by default it follows all of them. A drive that is in no group, as one that took the place of another, is followed by every fan.
- **Limits per drive:** each drive can have its own minimum, target and maximum instead of the common ones. The **Drives** tab shows the highest temperature the drive itself recommends. It is only a hint and is never applied by itself: some drives, such as the Seagate Exos, report 40 °C, well under the limit of their datasheet.
- **Extra sensors:** the temperature sensors of **Settings** count when they have a range: each asks for a speed in proportion between its minimum and maximum, and every fan runs at the higher of that and what its drives need.

### Safety rules

These hold in every mode, whatever the settings:

- **A hot drive** puts its fans at full speed: at its maximum temperature, or at 65 °C (80 °C for an NVMe drive) even when its maximum is set higher. In manual control it puts every fan at full speed, until you leave manual control. During a PWM test, which needs the fans, the maximum does not count: 65 °C (80 °C) stop the test.
- **Limits are capped.** Drive temperatures in the settings go up to 80 °C, and the limits of one drive up to 70 °C unless it is NVMe.
- **No temperatures, full speed.** Temperatures that stop coming in, or hddfancontrol stopping, put every fan at full speed. In manual control this applies only when drives are chosen, so that you can find out which fan is which before choosing them.
- **A drive that is gone, full speed.** When a drive that the fans follow is no longer on the host, every fan goes to full speed within a minute, until it is back or you take it out in **Settings**: a drive that was only dropped may still be getting hot. The other drives are measured all the same. If you would rather have the fans go on with those, set `LEAVE_OUT_DEAD_DRIVES=true`: an alert tells you about the drive all the same, and a fan that follows no other one runs at full speed. It holds for a drive that is still there and no longer answers, too.
- **A web UI that hangs, full speed.** If the program itself hangs, because of a disk that does not answer or an error of its own, a part of it that does nothing else puts the fans it controls at full speed within 40 seconds.
- **A missing reading is held.** A drive whose temperature turns empty (asleep, or a failed probe during heavy I/O) keeps its last temperature for five checks.
- **The fans go back.** When control ends, every PWM output gets its previous mode back, or stays at full speed with `RESTORE_FAN_SETTINGS=false`. So does one that its driver cannot give back to the motherboard, until the host starts again: with a Winbond W83795 (HP MicroServer N36L, N40L and N54L, some Supermicro boards) that is so at every stop.

## Spin-down

hd-idle spins the chosen drives down after an idle time. One time applies to every drive, and the drive list of **Settings** can set another per drive, where 0 keeps that drive spinning. Drives that are not chosen are never spun down. Use `auto` as the command type when there are SAS drives, which do not know the usual `ata` (the guided setup chooses it then), and `scsi` for USB enclosures that do not pass ATA commands. A SAS drive goes in standby and wakes up by itself when something uses it, which takes some seconds.

**Keep `/config` off the drives that have to sleep.** The web UI writes the history there every 30 seconds, so the drive that holds it, and with it every drive of its pool, never becomes idle. An SSD or the system drive will do.

## History, SMART data and names

- **History:** every 30 seconds the web UI stores the drive temperatures that hddfancontrol measured (each drive under its `/dev/disk/by-id` name, since `sda` can be another drive after a reboot), and the PWM and speed of every fan, in `/config/history.db` (SQLite). It keeps 30 days by default; longer windows are averaged, so a chart never has more than 600 points per line. When `/config` is on a USB stick or an SD card, let it write less often (**Write history every** in **Settings → Advanced**): the values are taken as often as before and wait in memory, and the page shows them all.
- **Logs:** besides the lines of hddfancontrol (but for what it repeats at every measure), hd-idle and the web UI, `docker logs` and the **Logs** tab show a `[temps]` line: the drives the fans follow (and the hottest one), the chosen fans with their PWM and speed, and the drives that are only monitored, with their last SMART temperature (`gone` for one that is no longer there). The line is written when a value changes by a degree or a percent, and at least every 10 minutes.
- **SMART:** `smartctl -a -n standby` reads the drives marked as monitored in **Settings** (by default, the drives the fans follow) every 6 hours by default, and when you press **Read SMART now**. A drive that sleeps then is not woken: it keeps its last data, and is read the next time that it is used. The temperature in the **Drives** tab is the present one, as in the overview, or that of the last reading, marked `SMART`, for a drive that is only monitored.
- **SMART self-tests:** set **Short/Long SMART self-test** in **Settings → Schedules** (cron expressions, such as `0 3 * * sun`) and the web UI starts the tests on every monitored drive. It never starts one on a sleeping drive (it tries again for 3 hours), runs the long test first, and starts no other test on that drive for a day. The drive runs the test by itself. Meanwhile it is not spun down, which would interrupt the test, and its SMART data is read every 5 minutes, so the result shows as soon as the test is over; a failed test is a SMART warning. TrueNAS can schedule self-tests too: use one or the other, not both. The web UI sees a test started by TrueNAS only at its next SMART read, and until then hd-idle may stop the drive.
- **Bay map:** in **Drives → Bay map**, draw the bays of the case (rows and columns as seen from the front) and put each drive in its bay. The overview then shows the drives as they sit in the case, with their temperature and any SMART problem, so you know at once which drive to pull. Each bay draws its drive at work: the platter of a hard drive turns while it spins and its head moves while it reads or writes, and an activity light follows the real I/O, taken from the kernel's counters, which never wake a drive. Kept in `/config/bays.json`.
- **Processor:** the **Control** card of the overview shows the share of busy time of the processors, the load average and the package temperature.
- **Names:** give a fan or a drive a name in the **Fans** tab or the drive list of **Settings**. Names are kept in `/config/labels.json`, and changing one does not restart fan control. Drives are named by their `/dev/disk/by-id` path, which does not change between boots.

## On a phone

The web UI fits a phone screen, and can go on its home screen as an app: in Safari on iPhone, **Share → Add to Home Screen**; in Chrome on Android, **⋮ → Add to Home screen**. It then opens full screen, without the browser bars. Chrome installs it as a real app only over HTTPS with a certificate it trusts ([HTTPS](#https) with your own certificate, or a reverse proxy); otherwise it is a shortcut that opens in the browser.

## Prometheus and Grafana

`/metrics` gives the state in the Prometheus text format: drive temperatures (and whether each drive sleeps), PWM and RPM of every fan, the speed fan control asks of each chosen fan, SMART state and warnings, alerts in force by kind, and whether the fans run at full speed for safety. Make an access token for it in the **Security** tab: it only reads, and works with the two-factor login too. A new token ends the one before: the log says `Wrong access token` while a program still uses that one.

```yaml
scrape_configs:
  - job_name: hddfancontrol
    scheme: https
    tls_config:
      insecure_skip_verify: true # for the self-signed certificate
    static_configs:
      - targets: ["truenas.lan:28462"]
    authorization:
      credentials: hfc_your-token
```

Over plain HTTP whoever is on the network could read the token, and `FORCE_HTTPS` refuses it. Without the two-factor login, the username and password work too (`basic_auth`). A program that knows no other way can send the token as the password of HTTP Basic, with any username.

## Alerts

The web UI watches for:

- a drive the fans follow at or above its maximum temperature (the alert ends 2 °C under it);
- a chosen fan that stops: 0 RPM for 2 minutes while its PWM value is well over its stop value (only fans that were seen turning, even before a restart, so a connector without a speed sensor never counts);
- SMART saying that a monitored drive is failing, or reporting a problem (an attribute under its threshold only in the past is shown on the drive card, not raised);
- a drive that is monitored, or that the fans follow, and is no longer on the host, or, with `LEAVE_OUT_DEAD_DRIVES`, no longer answers; or a monitored drive whose SMART data cannot be read;
- a drive the fans follow that says 0 °C and nothing else for 2 minutes after the start: a RAID card or a USB enclosure hides its temperature, or it has no sensor, and the fans take it for cold however hot it gets;
- a chosen fan that turns 15 % slower than it used to at the same PWM, which is how worn bearings show before the fan stops (the baseline is the first week of the fan's history, taken once that history is two weeks old, so `HISTORY_DAYS` must be 14 or more);
- drive temperatures that stop coming in, or an error in fan control itself, which put every fan at full speed;
- a chosen fan whose PWM value cannot be written for 2 minutes, so it is not controlled (the error is in the alert);
- a chosen fan whose chip can no longer be found (see [Troubleshooting](#troubleshooting));
- another temperature sensor of **Settings** that can no longer be found, or gives no temperature (an error, or one below zero): it is not measured, and if it has a range the fans run at full speed until it is back.

Each alert shows as a banner (**Noted, hide** hides it until it gets worse or comes back) and is logged (`[alerts]` in `docker logs`). When an address is set in **Settings → Notifications** or with `NOTIFY_URL`, the alert and its end are also sent there; **Send a test message** checks the address. The address depends on the format:

- **ntfy**: `https://ntfy.sh/your-topic` (pick a topic nobody can guess), or your own ntfy server.
- **Gotify**: `https://your-server/message?token=APP_TOKEN`, with format `gotify`.
- **json**: any webhook that takes a POST with `{"title", "message", "level"}` (`level` is `alert` or `ok`).

An `https://` server needs a certificate that everybody trusts, such as one of Let's Encrypt. For a server of your LAN with a self-signed one use its `http://` address; the log says when this is the reason.

A message that cannot be delivered (the router is still starting, the server is down) is tried again for up to a day; one that arrives late begins with the day and time it was written. A webhook has to answer within 10 seconds, with a status of 2xx: without an answer the log warns that the message may not have arrived, and it is not sent again.

Messages are never sent to the NAS itself (`localhost`, `127.0.0.1`) or to link-local addresses (`169.254.…`, `fe80::…`): for a server on the LAN, even one running on this NAS, use its LAN address (`http://192.168.1.10:2586/…`).

An alert that stays active can be sent again every few hours (**Remind every**), unless you marked it as noted. In the **quiet hours** only urgent alerts go out (a hot drive, fans at full speed, a failing or missing drive, missing fans or fans that cannot be controlled); the others, and the ends of alerts, are sent together when the quiet hours end. A **summary** can come on a schedule, with the highest and average temperature of each drive, the speed of each fan, the alerts and the SMART state since the previous summary. The quiet hours and the summary are set in **Settings → Schedules**.

### Schedules

Every schedule (SMART reads, self-tests, summary, quiet hours) is a cron expression as in crontab: `minute hour day month weekday`, with `*`, ranges (`1-5`), lists (`1,15`), steps (`*/6`), names (`mon`, `jan`) and the macros `@hourly`, `@daily`, `@weekly`, `@monthly`, `@yearly`. Each field offers a few ready-made ones and shows its next runs as you type; **Compose** next to it writes the expression from a small form (how often, at what time, on which days, or from one hour to another for the quiet hours). When both the day of the month and the weekday are given, either one is enough, as in cron. For the quiet hours every minute the expression matches is quiet: `* 22-23,0-6 * * *` is every night from 22 to 7. An empty field means never. The times are those of the server: set `TZ` on the container (TrueNAS apps run in UTC otherwise).

## Security

The container runs privileged, because the fans and the drives need it, so the web UI is built to keep the network away from root. In short:

- **Two processes.** The core, which drives the fans and the drives, runs as root and listens only on a Unix socket. The web server (the gateway) runs as an unprivileged user and passes on only the requests of a logged-in user.
- **No open first start.** Creating the credentials needs a one-time code written in the container's log.
- **Private networks and names of the LAN only**, by default: other addresses and other host names get a bare 403. [Behind a reverse proxy](#behind-a-reverse-proxy) with a public domain, set `WEBUI_HOSTS`; for other networks, `WEBUI_ALLOW`.
- **A second step at the login**, if you turn it on: see [Two-factor login](#two-factor-login).
- **Every change** needs a valid session, a header other sites cannot send and a matching origin, and goes to the audit log.

To reach the web UI from outside your network, use a VPN, or a reverse proxy with HTTPS in your LAN. The details, and how to report a vulnerability, are in [SECURITY.md](SECURITY.md).

### Two-factor login

In **Security → Two-factor login**, enter your password and press **Turn it on**. Scan the QR code with an authenticator app (Aegis, 2FAS, Google Authenticator, a password manager…) and enter the code that it shows. From then on the login asks for a code too, also when the credentials come from `WEBUI_USERNAME` and `WEBUI_PASSWORD`. The codes depend on the time, so the clock of the NAS has to be right.

**Keep the ten recovery codes** that the page shows at the end: each lets you in once without the phone. With the password and a code you can make new ones, or turn it all off.

Programs that read `/metrics` or the API then need an **access token**, which you make in the same tab: a password alone is refused. The token only reads.

**You forgot the password, or lost the phone and the recovery codes?** Press **Forgot the password, or lost the phone?** in the login page. A code appears in the log of the container, and only there (`docker logs hddfancontrol`; on TrueNAS **Apps → hddfancontrol → Logs**; on bare metal `sudo journalctl -u hddfancontrol-webui`): the last line with `LOGIN RESET`. With it, within 15 minutes, you choose a new username and password, and the two-factor login is off. Credentials set with `WEBUI_USERNAME` and `WEBUI_PASSWORD` stay as they are.

### HTTPS

The web UI speaks HTTPS on its own port (`ENABLE_TLS=false` turns it off). Without `TLS_CERT` and `TLS_KEY` it makes a self-signed certificate at the first start, in `/config/web/tls` (valid 10 years, for the host name, `localhost` and `127.0.0.1`): the browser warns once, and you accept it for that address. To avoid the warning, give your own certificate and key (PEM files, mounted in the container) with `TLS_CERT` and `TLS_KEY`. They may be symbolic links, as in the `live/` folder of certbot: mount the whole `/etc/letsencrypt`, read only, since those links lead to its `archive/` folder. The pair is read when the app starts: restart it after a renewal.

The same port still answers plain HTTP, so an old bookmark keeps working; with `FORCE_HTTPS=true` a page requested over HTTP sends the browser to the same address over HTTPS, and the API and `/metrics` refuse plain HTTP (403). `/healthz` stays on HTTP for the container health check. Behind a reverse proxy that terminates HTTPS, it goes by what the proxy says of the browser (`X-Forwarded-Proto`), so the proxy has to say it. The move to HTTPS is made by the browser from its own address bar, never from the `Host` header, which a client can forge. The web UI sends no `Strict-Transport-Security`: with a self-signed certificate the browser would then refuse the page instead of warning.

If the certificate cannot be read or made, the web UI starts over plain HTTP (no redirect) and says why in the log: the fans are controlled either way. Opened over plain HTTP from another host, the login page warns that the password would cross the network in clear text, with a link to the same address over HTTPS.

### Behind a reverse proxy

Give the web UI a host name of its own, such as `fans.example.com` (a folder, such as `example.com/fans/`, does not work), and write that name in `WEBUI_HOSTS`, unless it is a name of the LAN such as `fans.lan`. Point the proxy to `http://<host>:28462`. Caddy, Traefik, Nginx Proxy Manager and Apache need nothing else. nginx by itself does not pass on the name that the browser uses, nor its address, nor that it uses HTTPS:

```nginx
location / {
    proxy_pass http://192.168.1.10:28462;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

For the web UI every browser then has the address of the proxy: that is the one in the log, and ten wrong passwords in 15 minutes stop the logins through the proxy, whoever sent them, until the 15 minutes are over. The pages that are open go on, and you can still log in at `https://<host>:28462`.

To tell the browsers apart, write the address of the proxy in `WEBUI_TRUSTED_PROXIES`, as the log shows it after a login: `Login of admin (from 172.18.0.5)`. The web UI then takes the address of the browser from the proxy (`X-Forwarded-For`):

- the log says who logged in, and who changed what;
- ten wrong passwords stop only the address that sent them, and slow down the other logins through the proxy;
- `WEBUI_ALLOW` holds for the browsers too: one that comes from the Internet through the proxy gets a bare 403, unless you let its network in there (`all` is every address).

Write only addresses that nobody but the proxy has: whoever has one of them can claim to be anybody. Give a proxy in a container a fixed address, or write the network that only it is in, such as `172.18.0.0/16`. With two proxies in a row, write both. HAProxy needs `option forwardfor`.

## Environment variables

The variables of **Web UI and access**, the advanced ones and `TZ` are read only from the environment. The others can also be set in the web UI, which then stores them in `/config/settings.json`; from then on the file wins, and **Back to environment variables** deletes it.

### Web UI and access

| Variable | Default | Meaning |
|---|---|---|
| `WEBUI_USERNAME` | `admin` | Username, when `WEBUI_PASSWORD` is set |
| `WEBUI_PASSWORD` | — | Password of the web UI; without it, the first visit creates the credentials with the setup code of the log. In the list of the YAML (`- WEBUI_PASSWORD=…`) write a `$` in it twice (`$$`), since Docker Compose takes what follows a single one for the name of a variable, and no quotes around it, which would be part of it |
| `WEBUI_PORT` | `28462` | Port of the web UI (8080 before 0.9.0) |
| `WEBUI_HOST` | `0.0.0.0` | Address to listen on: `0.0.0.0` is every IPv4 address, `::` every address, IPv4 and IPv6 |
| `WEBUI_ALLOW` | private networks | Networks allowed to connect, as CIDRs separated by commas or spaces; `private` stands for the default networks, `all` for every address; loopback is always allowed. See [Security](#security) |
| `WEBUI_HOSTS` | names of the LAN | Host names the browser may use besides IP addresses and names of the LAN, separated by commas or spaces; `*.example.com` for subdomains, `any` for every name. Needed behind a reverse proxy with a public domain. See [Security](#security) |
| `WEBUI_TRUSTED_PROXIES` | — | Addresses of your reverse proxies, or their networks as CIDRs, separated by commas or spaces: the web UI takes from them the address of the browser. See [Behind a reverse proxy](#behind-a-reverse-proxy) |
| `ENABLE_TLS` | `true` | Serve HTTPS (and plain HTTP) on `WEBUI_PORT`; `false` serves plain HTTP only; see [HTTPS](#https) |
| `FORCE_HTTPS` | `false` | Redirect plain HTTP to HTTPS |
| `TLS_CERT`, `TLS_KEY` | — | Certificate and key (PEM) to use; without them a self-signed pair is made in `/config/web/tls`. They are copied to `/config/web-tls` at start, so the gateway can read them |

### Fan control

| Variable | Default | Meaning |
|---|---|---|
| `DRIVES` | — | Drives, separated by spaces: `/dev/disk/by-id/...` paths or interface names (`ata`) |
| `MONITOR_DRIVES` | the `/dev` paths of `DRIVES` | Drives whose SMART data is read and shown, `/dev/disk/by-id/...` paths separated by spaces; set but empty, none |
| `PWM` | — | Fans, as `PWM_PATH:START:STOP`, separated by spaces. From its first start on the web UI keeps each one with its chip: the path goes on standing for that fan when the chip gets another hwmon number |
| `CONTROL_MODE` | `curve` | `curve` or `auto` |
| `DRIVE_TEMP_RANGE` | `30 50` | Minimum and maximum temperature, °C |
| `TARGET_TEMP` | `40` | Target temperature of the auto mode, °C |
| `MIN_FAN_SPEED_PRCT` | `20` | Minimum fan speed, % |
| `INTERVAL` | `20s` | Check interval (`10s`, `1min`, …) |
| `AVERAGE` | `1` | Number of samples of each drive to average |
| `HWMONS` | — | Other temperature inputs, as `PATH[:MIN:MAX]`, separated by spaces; give the path under `/sys/class/hwmon/` (hddfancontrol cannot read a path with `:`, such as a PCI one under `/sys/devices/`) |
| `RESTORE_FAN_SETTINGS` | `true` | When the web UI stops, give the fans back their settings; `false` leaves them at full speed (a restart after a change always gives them back) |
| `VERBOSITY` | `INFO` | Log level of hddfancontrol: `TRACE`, `DEBUG`, `INFO`, `WARN` or `ERROR` |

### Spin-down

| Variable | Default | Meaning |
|---|---|---|
| `SPIN_DOWN_TIME_S` | `600` | Idle time before spin-down, seconds; `0` turns hd-idle off |
| `SPIN_DOWN_COMMAND` | `ata` | `ata`, `scsi`, or `auto`: `scsi` for a SAS drive and `ata` for any other |

### History, SMART and alerts

| Variable | Default | Meaning |
|---|---|---|
| `HISTORY_DAYS` | `30` | Days of history to keep, up to 365 (about 1.6 MB a day with 8 drives and 6 fans) |
| `HISTORY_WRITE_S` | `30` | Every how many seconds the history is written, up to `3600`. With 8 drives and 6 fans the disk of `/config` gets about 400 MB of writes a day, and 70 MB with `300`: a USB stick or an SD card lasts longer. A power cut loses the values not written yet |
| `SMART_SCHEDULE` | `0 */6 * * *` | When SMART is read (cron, see [Schedules](#schedules)); empty reads only on demand. The older `SMART_INTERVAL_H` (hours) still works |
| `SELFTEST_SHORT` | — | When a short SMART self-test starts (cron), such as `0 3 * * sun` |
| `SELFTEST_LONG` | — | When a long SMART self-test starts (cron), such as `0 3 1 * *` |
| `NOTIFY_URL` | — | Where alerts are sent (see [Alerts](#alerts)); empty, none |
| `NOTIFY_FORMAT` | `ntfy` | `ntfy`, `gotify` or `json` |
| `NOTIFY_LANGUAGE` | `en` | Language of the alerts: `en`, `it`, `es`, `fr`, `de`, `pt`, `ru`, `ja`, `zh`, `hi` or `ar` |
| `NOTIFY_REPEAT_H` | `0` | Every how many hours an alert that is still active is sent again, unless you marked it as noted; `0` sends it only once |
| `NOTIFY_QUIET` | — | Quiet hours, the minutes a cron expression matches, such as `* 22-23,0-6 * * *`: only urgent alerts go out, the rest when they end |
| `NOTIFY_SUMMARY` | — | When a summary is sent (cron), such as `0 9 * * mon` |
| `TZ` | — | Time zone of the container (such as `Europe/Rome`, capital letters included), for the schedules |

<details>
<summary><b>Advanced</b>: dead drives, the user of the web server, folders, programs, access log</summary>

| Variable | Default | Meaning |
|---|---|---|
| `LEAVE_OUT_DEAD_DRIVES` | `false` | When a drive that the fans follow is gone, or is there and no longer answers, let the fans go on with the others instead of running them all at full speed (see [Safety rules](#safety-rules)). Only for drives chosen one by one, not for an interface name such as `ata` |
| `WEBUI_USER` | `hddfancontrol-webui` | User the gateway (the web server) runs as; when it does not exist, or is root or in root's group, the web UI does not start (an error in the log) and the fans are still controlled |
| `CONFIG_DIR` | `/config` | Where settings, names, history and credentials are kept |
| `WEBUI_ACCESS_LOG` | `false` | Log every HTTP request with the client's address, in the gateway's lines (the page polls every few seconds) |
| `LOAD_SENSOR_MODULES` | `true` (`false` on bare metal) | Look for the fan chips at start and load their modules: with `sensors-detect --auto`, on a Gigabyte motherboard with the driver `it87` first |
| `CHECK_UPDATES` | `true` | Ask GitHub once a day for the latest release and name a newer one in the footer of the page; nothing about the host is sent |
| `HDDFANCONTROL_BIN`, `HDIDLE_BIN`, `SMARTCTL_BIN`, `SENSORS_DETECT_BIN`, `MODPROBE_BIN`, `OPENSSL_BIN` | from `PATH` | Programs to use |

</details>

## Resource use

The web UI is two Python processes with aiohttp, the core and the gateway, which use about 45 MB of memory each; a login briefly takes 16 MB more (scrypt), and hddfancontrol and hd-idle add a few MB. The compose example sets a 256 MB limit. The browser asks for data only while its tab is visible, the temperatures that hddfancontrol logs at every measure stay in memory (256 KB at most), and the history is written every 30 seconds in one transaction, or less often if you like (`HISTORY_WRITE_S`). The image is based on Alpine 3.25, with Python and aiohttp (3.14.5) from Alpine's own packages.

## Troubleshooting

Every problem that the web UI tells of has a code, such as `HFC-201`. **[The list of the codes](docs/errors.md)** says for each one what has happened and what to do: in the page the code is a link to it. In the log, `docker logs hddfancontrol 2>&1 | grep HFC-` shows every problem, and so does **Only problems** in the **Logs** tab.

**The Fans tab shows no PWM output.** The kernel module of the fan chip is not loaded. The web UI names the module it found and could not load; on TrueNAS, load it on the host as shown in [Installation](#truenas-scale). On bare metal it looks for the chip only when you tell it to: see [Bare metal](#bare-metal). If `dmesg` then shows a resource conflict with ACPI, the chip also needs the kernel option `acpi_enforce_resources=lax`; on TrueNAS SCALE, run `midclt call system.advanced.update '{"kernel_extra_options": "acpi_enforce_resources=lax"}'` in the shell and reboot. For the driver `it87` (Gigabyte motherboards among others) its own option is enough from Linux 6.2, and changes nothing else: `modprobe it87 ignore_resource_conflict=1`.

**The log says the gateway could write `/config`.** The settings folder must be writable by root only, since the core trusts what it finds there. The web UI removes the write permission of group and others by itself (also from a folder with the sticky bit, such as mode 1777), and gives the folder to root if the gateway owned it; when the host refuses (an ACL, NFS with root squash), the web UI does not start at all: the fans are still controlled, but the page is not served until the folder is fixed. Fix the permissions of the dataset (owner root, no write for others) and restart. Where the file system has no permissions at all (a Windows share open to everyone, a FAT or exFAT drive), the page is served, and a yellow banner says that the files are not protected: move `/config` to ext4, XFS, Btrfs or ZFS.

**You cannot log in any more.** Reset the login with a code from the log of the container: see [Two-factor login](#two-factor-login). If the code of your app is refused and the password is right, the clock of the NAS may be wrong: use a recovery code.

**It stays empty inside another page, such as a dashboard of Home Assistant or Organizr.** On purpose: the web UI lets no page show it in a frame, where you could be made to click on its buttons without seeing them. Link to it instead; for its values there are `/metrics` and the API (see [Prometheus and Grafana](#prometheus-and-grafana)).

**It asks for the setup code again after every restart.** `/config` is on a file system without owners (FAT, exFAT, a Windows share), where the web UI cannot keep its credentials: they last until the next start, as the log says. Keep `/config` on ext4, XFS, Btrfs or ZFS, or set `WEBUI_USERNAME` and `WEBUI_PASSWORD`. On a Windows share there is no history either, since SQLite cannot lock its file there.

**A yellow banner names a problem with permissions, devices or programs.** At start the web UI checks what it needs (root, a writable `/config`, the drives in `/dev`, the fan files, the capabilities for SMART and the sensor modules, the programs, the time zone) and says what to do for each one it lacks; the log has the same lines (`startup check:`). Most are fixed by `privileged: true` and the volumes of the example; restart after the fix. **Hide** hides one in that browser while it says the same.

**All the fans run at full speed.** The page says why. A drive may be at its maximum temperature, or gone from the host: plug it in again, or take it out in **Settings** if it is gone for good. Or the web UI does not know the temperatures: hddfancontrol does not run (the **Logs** tab has its last words; when they name a drive that does not answer any more, or one that has no temperature, such as a memory stick or a volume of a RAID controller, take it out in **Settings**). With `LEAVE_OUT_DEAD_DRIVES=true` the fans go on without such a drive by themselves.

**A banner says that `/config` cannot be written.** Its disk is full, or read only. Settings, names and history are not saved meanwhile, and the fans follow the drives as usual. Make room, and all goes on by itself, without a restart. Only in a container without any place in memory (no `tmpfs` on `/tmp` and no `/dev/shm`) the fans run at full speed until then, because the temperatures are logged in `/config` too.

**The web UI says it is read only.** `/sys` is mounted read only, which is what Docker does for a container that is not privileged, so no fan can be written: hddfancontrol and hd-idle do not start, and manual control and the PWM test are off. Set `privileged: true` (on TrueNAS SCALE, tick **Privileged** in the app settings) and restart the container.

**A fan does not react to its slider.** The header may be in DC mode, or the BIOS may hold it at a fixed speed. Set the header to PWM mode in the BIOS.

**A fan goes up and down at every check, or the log says that it was not in manual mode any more.** Something else drives it too: another program sets its speed, or gives it back to the motherboard, as `fancontrol` of lm-sensors does when it stops. The web UI takes the fan again at its next step, but two programs must not drive the same fans: turn the other one off (see [Installation](#installation)). After the host slept, the line in the log is nothing to worry about: at the wake-up the motherboard sets its fan chip up again.

**The BIOS shows the speed of a fan, the web UI shows 0 RPM or no such fan.** The BIOS reads the fan chips of the motherboard by itself, while the web UI sees only those that a driver of the Linux kernel reads. Some boards have two of them, and the kernel may know only one: on a Gigabyte X470 AORUS GAMING 7 WIFI, Linux 6.18 reads the ITE IT8792E but not the ITE IT8686E, which has the CPU fan and most case fans. The outputs you see are then those of the IT8792E, at 0 RPM when nothing is plugged into them. When the web UI finds a chip without a driver, the **Fans** tab and the log name it (on bare metal, only with `LOAD_SENSOR_MODULES=true`); on a Gigabyte motherboard with two chips they say that there is one, without its model. If `sudo modprobe it87` answers `No such device` on a Gigabyte motherboard, your kernel has no driver for its fan chip. No setting of the web UI can add a driver: it comes with a newer kernel (Linux 7.5 for the IT8686E), and the fans of the chip show up as soon as your system has it. Until then, set their curve in the BIOS.

**The Fans tab says that this kernel has no driver for an ITE IT8613E.** Many small NAS have this chip, such as the UGREEN DXP4800 and the TerraMaster F4-424 Pro. Linux drives it from version 7.4, and the web UI loads the driver by itself. Until your system has it, set the curve in the BIOS, or install on the host the driver [it87](https://github.com/frankcrawford/it87) from outside the kernel, which works with older kernels too (TrueNAS does not let you install it). With Linux 7.4 or later, the log says why the driver could not be loaded: load it on the host with `sudo modprobe it87`.

**The Fans tab says that this kernel has no driver for an ITE IT5570, IT5571 or IT8528.** On some NAS and mini PCs this embedded controller drives the fans in the place of a fan chip: many QNAP NAS (IT8528), the Minisforum N5 (IT5571), the ZimaCube and some mini PCs (IT5570). Each maker programs it in its own way, so the Linux kernel has no driver for it. There are some for single machines, to install on the host: [qnap8528](https://github.com/0xGiddi/qnap8528) for QNAP, [minisforum-n5-it5571](https://github.com/ltdstudio/minisforum-n5-it5571) for the Minisforum N5 with Unraid, [zimacube-ec](https://github.com/cyanide-burnout/zimacube-ec) for the ZimaCube, [it5570-fan](https://github.com/passiveEndeavour/it5570-fan) for the AceMagic W1. Take only the one made for your machine: the same controller in another one keeps its fans elsewhere, and a driver that does not notice reads and writes the wrong places. Once it is loaded, its fans show in the **Fans** tab like any other. These drivers are not ours, and we have not tried them: tell us how it goes.

**The fans of an MSI or ASRock motherboard show, but cannot be chosen.** Many MSI motherboards, and some of ASRock, have a Nuvoton NCT6683D, NCT6686D or NCT6687D. Up to Linux 7.4 the driver of the kernel for these chips (`nct6683`) only shows the fans, whatever the container may do, and the **Fans** tab says so. Linux 7.5 can control them on many MSI motherboards and on a few of ASRock. Until your system has it, set their curve in the BIOS, or install on the host the driver [nct6687d](https://github.com/Fred78290/nct6687d) and load it at boot in the place of `nct6683`: it is not part of the kernel, and controls them on many MSI motherboards (TrueNAS does not let you install it). Some graphics cards only show their fan, too.

**On a Gigabyte motherboard some fans are gone, often those of SYS_FAN4 to SYS_FAN6.** Many of these motherboards have a second fan chip (ITE IT8790E, IT8792E, IT8795E or IT87952E), and `sensors-detect` can block it. On the recent ones no driver finds the chip any more, and even the BIOS may not be able to set it up. A reboot does not always bring it back, because the chip has power as long as the machine is plugged in: shut down, unplug the machine for a minute, then start it again. Up to version 0.16.0 the Docker image ran `sensors-detect` at every start. The web UI now lets the driver `it87` look for the chips of these motherboards, and runs `sensors-detect` only when the driver finds none. Do not run it by hand there, and do not load the drivers of other fan chips (`nct6775`), which can do the same. The recent motherboards also need Linux 6.10 or later: before, `it87` itself blocked their second chip.

**Still no fan, or a server whose fans belong to its BMC (Dell iDRAC, HPE iLO).** In **Fans → Hardware not supported?**, **Prepare a support request** fills in a [hardware support request](https://github.com/anto294/hddfancontrol_webui/issues/new?template=hardware_support.yml) from the host: you see it all, then open it on GitHub, name the machine and say what you need. Or open the form yourself: it says which commands to run and what to paste. Either way, support can be added for hardware we do not own.

**The hwmon number of the fan chip changed after a reboot or a system update.** Linux numbers hwmon devices in the order they appear, so `hwmon3` can become `hwmon4`, for example after a TrueNAS update loads the modules in another order. The web UI keeps each chosen fan with its chip (`/sys/devices/platform/nct6775.656`, for example), also one of the `PWM` variable: at start it finds the chip under its new number, corrects the settings and the fan's name, and says so in the log. If the chip is not there at all (its module is not loaded, or a new kernel names it differently), those fans alone are not controlled, and never another chip's outputs in their place; a banner and an alert name them. The other fans are controlled and the drives watched meanwhile. The web UI looks for the chip again every minute and after **Scan again**, and controls those fans as soon as it is back: loading the module is enough. It does the same for a chip that goes away or changes number while the web UI runs, such as a USB fan controller plugged in again. Otherwise, choose the fans again in **Settings**; or, for those of the variables, delete `/config/environment-places.json` and restart: their paths are then taken as they are.

The other temperature sensors of **Settings** are kept with their chip in the same way, and found under its new number. A sensor whose chip is not there is not measured, and never another chip's temperature in its place; the drives are measured all the same. If that sensor has a range, the fans run at full speed until it is back, since nobody knows what it would ask for: an alert names it. Load the module of its chip, or untick the sensor in **Settings**.

**A drive never sleeps.** Something reads or writes it: a pool scrub, SMART tests, an app, or the web UI when its `/config` is on that drive or its pool (see [Spin-down](#spin-down)). Otherwise the web UI leaves it alone: it reads temperatures only through hddfancontrol, which leaves sleeping drives alone, and SMART data only with `-n standby`.

## How it works

[docs/](docs/README.md) explains the inside of the web UI and the reasons behind it: the processes and where the data lives, how the fans are driven and the safety rules, SMART and alerts, the security design, the page, and a list of every design choice with its reason.

## Contributing

Bug reports, hardware reports and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) for the setup, the checks and the conventions. Vulnerabilities go through [SECURITY.md](SECURITY.md).

## Support the project

The web UI is free software, made in spare time. If it is useful to you, the simplest way to say so is to ⭐ **star the repository**: it helps other NAS owners find it. To support its development, use the **Sponsor** button at the top of this page, or [buy me a coffee](https://buymeacoffee.com/anto294). Bug reports and hardware reports are welcome in the [issues](https://github.com/anto294/hddfancontrol_webui/issues): **Prepare a support request** in the Fans tab fills one in with what it needs.

## Credits and license

- [hddfancontrol](https://github.com/desbma/hddfancontrol) by desbma (GPL-3.0) measures the drive temperatures without waking the drives. It is built with one change, [`packaging/hddfancontrol.patch`](packaging/hddfancontrol.patch), which lets it go on while a SAS drive sleeps.
- [hd-idle](https://github.com/adelolmo/hd-idle) by adelolmo (GPL-3.0) spins the drives down. It is built with one change, [`packaging/hd-idle.patch`](packaging/hd-idle.patch), which counts all the I/O of a drive.
- [sdparm](https://github.com/doug-gilbert/sdparm) by Douglas Gilbert (BSD) reads the state of SAS drives.

This project is released under the [GNU General Public License v3.0](LICENSE). The image and the release tarballs include the programs above, under their own licenses.
