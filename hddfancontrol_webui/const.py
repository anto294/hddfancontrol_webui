"""Constants shared by the modules of the web UI."""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

# The words that a true/false environment variable or setting takes for true, and for false.
TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off")
# The variables whose quotes are their own: a password may have them.
QUOTED_VARIABLES = ("WEBUI_USERNAME", "WEBUI_PASSWORD")


# ---------------------------
#   unquoted
# ---------------------------
def unquoted(value: str) -> str:
    """The value of an environment variable without the quotes around it, which a list in the YAML (- NAME="value") leaves there."""
    value = value.strip()
    return value[1:-1].strip() if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value


# ---------------------------
#   env_flag
# ---------------------------
def env_flag(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    """Read a true/false environment variable of env (the core's or the gateway's).

    Missing or empty is default. What is neither is false, and the log says
    so: HTTPS would be off, or the fan chips not looked for, without a word.
    """
    value = env.get(name, "").strip().lower()
    if not value:
        return default
    if value not in TRUE_WORDS + FALSE_WORDS:
        _LOGGER.error("%s is neither true nor false (%r): taken for false (HFC-118)", name, value)
    return value in TRUE_WORDS


# ---------------------------
#   since_boot
# ---------------------------
def since_boot() -> float:
    """The seconds since the host started, those that it slept too: a clock that nobody sets. time.monotonic stops with the host."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


# ---------------------------
#   local_time
# ---------------------------
def local_time(stamp: float) -> str:
    """A time of the host for the log and the messages, 2027-01-02 08:00: nobody knows there whether who reads has the month first."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))


# ---------------------------
#   _version
# ---------------------------
def _version() -> str:
    """The version without a leading "v": APP_VERSION in the image, the package version on bare metal, else "dev".

    The image gets the release tag (v0.3.0) as APP_VERSION; the web UI adds
    the "v" itself.
    """
    if os.environ.get("APP_VERSION"):
        return re.sub(r"^v(?=\d)", "", os.environ["APP_VERSION"])
    try:
        version = metadata.version("hddfancontrol-webui")
    except metadata.PackageNotFoundError:
        return "dev"
    return "dev" if version == "0.0.0" else version


VERSION = _version()

DEFAULT_CONFIG_DIR = Path("/config")
SETTINGS_FILE = "settings.json"
# The state of each fan output before the web UI took it, kept for a run after an unclean exit.
PWM_STATE_FILE = "pwm-state.json"
# The chips of the fans and sensors that the environment names by their paths (SettingsStore.keep_places).
ENV_PLACES_FILE = "environment-places.json"
TEMP_LOG_DIR = "templog"
TEMP_LOG_FILE = "temps.jsonl"
# The logs of days gone that hddfancontrol keeps next to it: nobody reads them, the history is in HISTORY_DB. With
# more than one it renames them all at each change of day, and exits, at every try, when one of the numbers is missing.
TEMP_LOG_KEPT = 1
# In memory the log is emptied once it has these many bytes: only its last line is ever read.
TEMP_LOG_ROOM = 256 * 1024

DEFAULT_PORT = 28462

HDDFANCONTROL_BIN = "hddfancontrol"
HDIDLE_BIN = "hd-idle"
SENSORS_DETECT_BIN = "sensors-detect"
MODPROBE_BIN = "modprobe"
SMARTCTL_BIN = "smartctl"
SDPARM_BIN = "sdparm"
# hddfancontrol needs a fan to drive. When the web UI drives the fans, it
# gets this command, which does nothing, and only measures.
FAN_CMD_NOOP = "/bin/true"
HISTORY_DB = "history.db"
# How often the recorder stores fan speeds and the newest temperatures.
RECORD_PERIOD = 30.0

# A time saved further ahead than this comes from a clock that was wrong (a boot with an empty battery and no
# network, a wrong date in the BIOS) and has been set since: it is not trusted, or nothing would run before that
# date. A day: a clock that takes local time for UTC stays within.
AHEAD_MAX_S = 86400.0

# Names of the processes, as they appear in the logs and in the API.
SOURCE_HDDFANCONTROL = "hddfancontrol"
SOURCE_HDIDLE = "hd-idle"
SOURCE_PWM_TEST = "pwm-test"
SOURCE_SENSORS = "sensors"
SOURCE_FAN_CONTROL = "fan-control"
SOURCE_WEBUI = "webui"
SOURCE_TEMPS = "temps"
SOURCE_ALERTS = "alerts"
SOURCE_BMC = "bmc"

LOG_BUFFER_LINES = 2000

# A daemon that exits is started again after this many seconds, doubled after
# every quick exit up to the maximum. One that ran for RESTART_RESET_AFTER
# seconds starts again from the first delay.
RESTART_DELAY_MIN = 5.0
RESTART_DELAY_MAX = 60.0
RESTART_RESET_AFTER = 60.0

# hddfancontrol puts the fans back as they were (or at full speed) when it
# gets SIGTERM, so it is given time before SIGKILL.
STOP_TIMEOUT = 15.0

# Manual control ends by itself when no web page has asked for the status
# (every few seconds while one is open and visible) for this long: a page
# closed in manual control must not leave the fans where they were set.
MANUAL_IDLE_TIMEOUT = 120.0
MANUAL_WATCH_PERIOD = 10.0

# While the chip of a chosen fan or sensor is missing (its module loaded after
# the start, by an Init Script), or may have gone since the start, the
# supervisor looks for it again this often, and uses it as soon as it is back.
PLACE_PERIOD = 60.0

# The history endpoint never returns more points per series than this,
# whatever the window: older points are averaged together.
HISTORY_MAX_POINTS = 600
HISTORY_MAX_HOURS = 24 * 365

# Privilege separation (gateway.py): the gateway, run as WEBUI_USER, holds the
# port, TLS, the login and the static files, and passes the requests it let
# through to the core over a Unix socket, with these headers. The core trusts
# them because only the gateway can connect to that socket; the gateway drops
# any that a client sent.
SOURCE_GATEWAY = "gateway"
SOURCE_AUDIT = "audit"
# A one-time code that the gateway writes in the log (gateway.SetupCode), which the page must not show (LogBuffer).
LOGIN_CODE = re.compile(r"\b[0-9a-f]{4}(?:-[0-9a-f]{4}){3}\b")
DEFAULT_WEB_USER = "hddfancontrol-webui"
WEB_DIR = "web"
CORE_SOCKET_ENV = "HFC_CORE_SOCKET"
WEB_DIR_ENV = "HFC_WEB_DIR"
HEADER_USER = "X-Webui-User"
HEADER_CLIENT = "X-Webui-Client"
# On a request that is not of our page: it must not keep manual control alive (Supervisor.touch_manual).
HEADER_PROGRAM = "X-Webui-Program"

# EXPERIMENTAL (bmc.py): the fans of a Dell server, driven through its iDRAC,
# show as this one PWM output; the temperatures of any BMC as inputs whose
# path starts with BMC_TEMP_PREFIX (shown only: hddfancontrol cannot read them).
BMC_PWM = "ipmi:fans"
BMC_TEMP_PREFIX = "ipmi:temp/"
