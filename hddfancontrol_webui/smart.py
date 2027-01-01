"""Read the SMART data of the drives with smartctl, without waking them.

smartctl runs with ``-n standby``: a drive that sleeps is not read, and its
last data stays as it was. The JSON output (``--json=o``, with the text that
it would have written without) is reduced to what the web UI shows, plus the
attribute table for the details.
"""

from __future__ import annotations

import json
import re
import subprocess  # nosec B404  # only its constants: aio.run_program starts the programs
from typing import Any

from .aio import run_program
from .const import SDPARM_BIN, SMARTCTL_BIN
from .drivedb import lookup

# ATA attributes that should stay at 0 on a healthy drive.
WATCHED_ATTRIBUTES = {
    5: "reallocated_sectors",
    10: "spin_retries",
    187: "reported_uncorrectable",
    196: "reallocation_events",
    197: "pending_sectors",
    198: "offline_uncorrectable",
    199: "crc_errors",
}
COUNTERS = {4: "start_stop_count", 193: "load_cycle_count"}
# What smartctl calls one of these where the drive uses its number for something else, or for nothing: the names of its drive
# database (drivedb.h of smartmontools 8.0). The gigabytes that some SSDs have read and written are no CRC errors.
_OTHER_MEANING = re.compile(
    r"Not_In_Use|Unknown_|Bogus_|Host_|_Sectors_Tot_|Spare_Block|ECC_Error_Count|Dynamic_Remaps|Power_Fail"
)
# The pending sectors of the SSDs of Crucial. Of an MX500 they go from 0 to 1 and back by themselves, as drivedb.h says.
_FLIPS = "Current_Pending_ECC_Cnt"
WEAR_WARNING = 90
# The transports of a drive that speaks SCSI itself, as smartctl numbers them: Fibre Channel, parallel SCSI, SAS. On USB it is
# the enclosure that answers, and its zeros say nothing of the drive in it.
_SCSI_TRANSPORTS = (0, 1, 6)
# The fields of a summary kept day by day in the trend (History.record_smart).
TREND_KEYS = (
    "reallocated_sectors",
    "reallocation_events",
    "pending_sectors",
    "offline_uncorrectable",
    "reported_uncorrectable",
    "crc_errors",
    "spin_retries",
    "media_errors",
    "percentage_used",
    "available_spare",
    "power_on_hours",
)
# A failing drive can keep smartctl waiting for minutes; the SMART refresh
# reads the drives one after the other and must not hang on one.
SMARTCTL_TIMEOUT = 120.0
# sdparm only asks a drive that has just answered smartctl whether it is ready.
SDPARM_TIMEOUT = 20.0

# Bits of the smartctl exit status. The first is also what it gives for a device
# whose type it cannot tell, as behind many USB bridges: it read nothing then.
EXIT_COMMAND_FAILED = 0x01
EXIT_OPEN_FAILED = 0x02
EXIT_SMART_FAILING = 0x08
# The modes in which smartctl leaves a drive alone (-n standby), as its messages name them; the last one of a SAS drive.
ASLEEP_MODES = ("STANDBY", "SLEEP", "LOW POWER")
# A SAS drive that was stopped, or a USB enclosure without ATA commands, is in no such mode, but it is not ready: smartctl
# gives up, and says so in its text alone. It says the same of a drive that cannot start any more: sdparm tells which.
_NOT_READY = re.compile(r"device is NOT READY|device becoming ready", re.I)
_STOPPED = re.compile(r"initializing command required|becoming ready|standby|low power", re.I)

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_FAILING = "failing"
STATUS_STANDBY = "standby"
STATUS_ERROR = "error"


# ---------------------------
#   failed_now
# ---------------------------
def failed_now(when_failed: str | None) -> bool:
    """Whether the when_failed of an attribute means it is under its threshold now.

    smartctl says "now", or "past" for an attribute that went under its
    threshold once and came back (often the airflow temperature of a drive
    that ran hot): that is history, not a failure. Anything else that is
    not empty counts as now.
    """
    when = (when_failed or "").strip().lower()
    return bool(when) and when not in ("past", "in_the_past")


# ---------------------------
#   _messages
# ---------------------------
def _messages(data: dict[str, Any]) -> list[str]:
    """Return the messages smartctl printed."""
    return [str(m.get("string", "")) for m in data.get("smartctl", {}).get("messages", []) if isinstance(m, dict)]


# ---------------------------
#   _text
# ---------------------------
def _text(data: dict[str, Any]) -> list[str]:
    """The lines that smartctl would have written without JSON (--json=o), but the empty ones."""
    lines = data.get("smartctl", {}).get("output", [])
    return [line.strip() for line in lines if isinstance(line, str) and line.strip()]


# ---------------------------
#   _why
# ---------------------------
def _why(data: dict[str, Any]) -> list[str]:
    """Why smartctl gave up: its messages, or of a SAS drive, for which it has none, the last line of its text that says it."""
    return _messages(data) or [line for line in _text(data) if "mandatory SMART command" not in line][-1:]


# ---------------------------
#   _asleep
# ---------------------------
def _asleep(data: dict[str, Any], exit_code: int) -> bool:
    """Whether smartctl left the drive alone because it sleeps."""
    messages = " ".join(_messages(data)).upper()
    return bool(exit_code & EXIT_OPEN_FAILED) and any(mode in messages for mode in ASLEEP_MODES)


# ---------------------------
#   _ata_test_result
# ---------------------------
def _ata_test_result(value: int) -> int:
    """The result of an ATA self-test from smartctl's status value.

    smartctl gives the whole status byte: the result in the high nibble,
    the tenths left to run in the low one (121 is result 7, 90 % left).
    A value under 16 is read as the result itself, for older versions;
    result 0 (no error) always comes with nothing left, so the two never
    clash.
    """
    return value >> 4 if value > 15 else value


# ---------------------------
#   _testing
# ---------------------------
def _testing(data: dict[str, Any]) -> bool:
    """Whether the drive runs a self-test now: ATA (its first one too, while the log is empty), SCSI or NVMe."""
    ata = data.get("ata_smart_data", {}).get("self_test", {}).get("status", {})
    nvme = data.get("nvme_self_test_log") or {}
    return (
        "remaining_percent" in ata
        or data.get("scsi_self_test_0", {}).get("self_test_in_progress") is True
        or data.get("scsi_self_test_status", {}).get("in_progress") is True  # smartctl 8.0
        or bool(nvme.get("current_self_test_operation", {}).get("value"))
    )


# ---------------------------
#   _selftest
# ---------------------------
# Results of an ATA self-test that mean the drive failed it; NVMe and SCSI the same.
ATA_TEST_FAILED = range(3, 9)
NVME_TEST_FAILED = (5, 6, 7)
SCSI_TEST_FAILED = range(3, 8)


def _selftest(data: dict[str, Any]) -> dict[str, Any] | None:
    """The newest self-test of the drive: type, result, whether it passed (None: unknown), hours, and whether one runs."""
    ata = data.get("ata_smart_self_test_log", {}).get("standard", {}).get("table") or []
    if ata:
        entry = ata[0]
        status = entry.get("status", {})
        passed = status.get("passed")
        value = status.get("value")
        if passed is None and isinstance(value, int) and _ata_test_result(value) in ATA_TEST_FAILED:
            passed = False
        return {
            "type": entry.get("type", {}).get("string", ""),
            "result": status.get("string", ""),
            "passed": passed,
            "hours": entry.get("lifetime_hours"),
            "running": _testing(data),
        }
    nvme = data.get("nvme_self_test_log") or {}
    table = nvme.get("table") or []
    if table:
        entry = table[0]
        result = entry.get("self_test_result", {})
        value = result.get("value")
        return {
            "type": entry.get("self_test_code", {}).get("string", ""),
            "result": result.get("string", ""),
            # 0 passed, a failure code failed; aborted (1-4, 8, 9) says nothing.
            "passed": False if value in NVME_TEST_FAILED else True if value == 0 else None,
            "hours": entry.get("power_on_hours"),
            "running": _testing(data),
        }
    scsi = data.get("scsi_self_test_0") or {}
    if scsi:
        result = scsi.get("result", {})
        value = result.get("value")
        return {
            "type": scsi.get("code", {}).get("string", ""),
            "result": result.get("string", ""),
            # 0 passed, 3 to 7 failed; aborted (1, 2) and under way (15) say nothing.
            "passed": False if value in SCSI_TEST_FAILED else True if value == 0 else None,
            "hours": scsi.get("power_on_time", {}).get("hours"),
            "running": _testing(data),
        }
    return None


# ---------------------------
#   _counted
# ---------------------------
def _counted(attribute: dict[str, Any]) -> int | None:
    """What an attribute of WATCHED_ATTRIBUTES or COUNTERS counts; None when it is something else for this drive.

    It is the number that smartctl prints, not the raw value: some drives
    keep other numbers in its upper bytes, and smartctl, which knows, prints
    "0 (2000 0)" for 8589934592000.
    """
    name, raw = str(attribute.get("name", "")), attribute.get("raw", {})
    if _OTHER_MEANING.search(name):
        return None
    printed = re.match(r"\d+(?![\dx])", str(raw.get("string", "")))
    number = int(printed.group()) if printed else raw.get("value")
    if name == _FLIPS and number == 1:
        return 0
    return number if isinstance(number, int) else None


# ---------------------------
#   _scsi_counters
# ---------------------------
def _scsi_counters(data: dict[str, Any]) -> dict[str, int]:
    """The counters of a SAS drive, which has no ATA attributes, by the names of those that count the same thing.

    Its grown defects are the sectors that it has put aside since it left
    the factory; its uncorrected errors, those of reads, writes and
    verifies. Empty for any other drive, and behind USB (_SCSI_TRANSPORTS).
    """
    if data.get("scsi_transport_protocol", {}).get("value") not in _SCSI_TRANSPORTS:
        return {}
    log = data.get("scsi_error_counter_log", {})
    errors = [n for page in log.values() if isinstance(n := page.get("total_uncorrected_errors"), int)]
    cycles = data.get("scsi_start_stop_cycle_counter", {})
    counters = {
        "reallocated_sectors": data.get("scsi_grown_defect_list"),
        "reported_uncorrectable": sum(errors) if errors else None,
        # Some hard drives answer this too, with a 0.
        "percentage_used": data.get("scsi_percentage_used_endurance_indicator") if data.get("rotation_rate") == 0 else None,
        "start_stop_count": cycles.get("accumulated_start_stop_cycles"),
        "load_cycle_count": cycles.get("accumulated_load_unload_cycles"),
    }
    return {key: count for key, count in counters.items() if isinstance(count, int)}


# ---------------------------
#   summarize
# ---------------------------
def summarize(data: dict[str, Any], exit_code: int) -> dict[str, Any]:
    """Reduce the JSON of 'smartctl --json=o -a -l scttemp' to what the web UI shows."""
    if exit_code & (EXIT_COMMAND_FAILED | EXIT_OPEN_FAILED) and "smart_status" not in data:
        return {"status": STATUS_STANDBY} if _asleep(data, exit_code) else {"status": STATUS_ERROR, "messages": _why(data)}

    summary: dict[str, Any] = {
        "model": data.get("model_name") or data.get("scsi_model_name") or "",
        "serial": data.get("serial_number", ""),
        "firmware": data.get("firmware_version", ""),
        "capacity_bytes": data.get("user_capacity", {}).get("bytes"),
        "passed": data.get("smart_status", {}).get("passed"),
        "temperature": data.get("temperature", {}).get("current"),
        "power_on_hours": data.get("power_on_time", {}).get("hours"),
        "power_cycles": data.get("power_cycle_count"),
        "testing": _testing(data),
        "warnings": [],
        "attributes": [],
        "failed_past": [],
    }
    # What the drive is: from the drive database of smartctl, the drive itself and drivedb.py.
    rpm = data.get("rotation_rate")
    sct = data.get("ata_sct_status", {}).get("temperature", {})
    # The limits the drive is made for are in the SCT temperature history;
    # some drives also give them in the status.
    limits = data.get("ata_sct_temperature_history", {}).get("temperature", {})
    speed = data.get("interface_speed", {})
    summary.update(
        family=data.get("model_family", ""),
        rpm=rpm if isinstance(rpm, int) and rpm > 0 else None,
        ssd=rpm == 0,
        form_factor=data.get("form_factor", {}).get("name", ""),
        protocol=data.get("device", {}).get("protocol", ""),
        link_max=speed.get("max", {}).get("string", ""),
        link_now=speed.get("current", {}).get("string", ""),
        temp_limit=limits.get("op_limit_max", sct.get("op_limit_max", data.get("temperature", {}).get("op_limit_max"))),
        # Some SSDs keep none, and say 0 or -127.
        temp_lifetime_max=hottest if isinstance(hottest := sct.get("lifetime_max"), int) and hottest > 0 else None,
        catalog=lookup(summary["model"], None if rpm is None else rpm > 0),
    )
    for attribute in data.get("ata_smart_attributes", {}).get("table", []):
        attr_id = attribute.get("id")
        raw = attribute.get("raw", {})
        summary["attributes"].append(
            {
                "id": attr_id,
                "name": attribute.get("name", ""),
                "value": attribute.get("value"),
                "worst": attribute.get("worst"),
                "thresh": attribute.get("thresh"),
                "raw": raw.get("string", raw.get("value")),
                "failed": attribute.get("when_failed", ""),
                "failed_now": failed_now(attribute.get("when_failed")),
            }
        )
        key = WATCHED_ATTRIBUTES.get(attr_id) or COUNTERS.get(attr_id)
        if key and (count := _counted(attribute)) is not None:
            summary[key] = count
            if count > 0 and attr_id in WATCHED_ATTRIBUTES:
                summary["warnings"].append(key)
        if failed_now(attribute.get("when_failed")):
            summary["warnings"].append("attribute_failed")
        elif attribute.get("when_failed"):
            summary["failed_past"].append(attribute.get("name") or str(attr_id))

    for key, count in _scsi_counters(data).items():
        summary[key] = count
        if count > 0 and key in WATCHED_ATTRIBUTES.values():
            summary["warnings"].append(key)
        elif key == "percentage_used" and count >= WEAR_WARNING:
            summary["warnings"].append("worn_out")

    test = _selftest(data)
    if test is not None:
        summary["selftest"] = test
        if test["passed"] is False:
            summary["warnings"].append("selftest_failed")

    nvme = data.get("nvme_smart_health_information_log")
    if isinstance(nvme, dict):
        for key in ("percentage_used", "available_spare", "media_errors", "critical_warning", "unsafe_shutdowns"):
            summary[key] = nvme.get(key)
        if (nvme.get("percentage_used") or 0) >= WEAR_WARNING:
            summary["warnings"].append("worn_out")
        if (nvme.get("media_errors") or 0) > 0:
            summary["warnings"].append("media_errors")
        if (nvme.get("critical_warning") or 0) != 0:
            summary["warnings"].append("critical_warning")

    summary["warnings"] = list(dict.fromkeys(summary["warnings"]))
    if summary["passed"] is False or exit_code & EXIT_SMART_FAILING:
        summary["status"] = STATUS_FAILING
    elif summary["warnings"]:
        summary["status"] = STATUS_WARNING
    else:
        summary["status"] = STATUS_OK
    return summary


# ---------------------------
#   trend_values
# ---------------------------
def trend_values(summary: dict[str, Any]) -> dict[str, float]:
    """The numbers of a summary that the trend keeps (TREND_KEYS); a missing or odd value is left out."""
    return {
        key: float(value)
        for key in TREND_KEYS
        if isinstance(value := summary.get(key), int | float) and not isinstance(value, bool)
    }


# ---------------------------
#   _not_ready
# ---------------------------
async def _not_ready(device: str, data: dict[str, Any], exit_code: int, sdparm: str) -> dict[str, Any] | None:
    """The answer for a SAS drive that is not ready: it sleeps, or an error with the reason. None for any other drive.

    Without sdparm, which hddfancontrol needs too for such a drive, it
    counts as asleep: that is what it is nearly always.
    """
    if not exit_code & EXIT_OPEN_FAILED or not any(map(_NOT_READY.search, _text(data))):
        return None
    try:
        _, output = await run_program(
            sdparm, "-v", "--command=ready", device, stderr=subprocess.STDOUT, limit_s=SDPARM_TIMEOUT
        )
    except TimeoutError:
        return {"status": STATUS_ERROR, "messages": [f"sdparm did not answer within {SDPARM_TIMEOUT:g} s"]}
    except OSError:
        return {"status": STATUS_STANDBY}
    reason = re.search(r"Additional sense: *(.+)", output.decode(errors="replace"))
    if reason is None or _STOPPED.search(reason.group(1)):
        return {"status": STATUS_STANDBY}
    return {"status": STATUS_ERROR, "messages": [reason.group(1).strip()]}


# ---------------------------
#   read_smart
# ---------------------------
async def read_smart(
    device: str, smartctl: str = SMARTCTL_BIN, limit_s: float = SMARTCTL_TIMEOUT, sdparm: str = SDPARM_BIN
) -> dict[str, Any]:
    """Run smartctl on a drive and summarize what it says. It gets limit_s seconds."""
    try:
        code, output = await run_program(
            smartctl,
            "--json=o",
            "-a",
            # SCT status (the highest temperature it has seen) and history (the limits it is made for).
            "-l",
            "scttemp",
            "-n",
            "standby",
            device,
            stderr=subprocess.DEVNULL,
            limit_s=limit_s,
        )
    except TimeoutError:
        return {"status": STATUS_ERROR, "messages": [f"smartctl did not answer within {limit_s:g} s"]}
    except OSError as err:
        return {"status": STATUS_ERROR, "messages": [str(err)]}
    try:
        data = json.loads(output.decode(errors="replace"))
    except json.JSONDecodeError:
        return {"status": STATUS_ERROR, "messages": ["smartctl gave no JSON"]}
    if not isinstance(data, dict):
        return {"status": STATUS_ERROR, "messages": ["smartctl gave no JSON"]}
    return await _not_ready(device, data, code, sdparm) or summarize(data, code)


# ---------------------------
#   start_selftest
# ---------------------------
async def start_selftest(
    device: str, kind: str, smartctl: str = SMARTCTL_BIN, limit_s: float = 60.0, sdparm: str = SDPARM_BIN
) -> dict[str, Any]:
    """Start a "short" or "long" self-test, unless the drive sleeps. The drive runs it by itself.

    Returns {"status": "started"}, {"status": "standby"}, or {"status": "error", "messages": [...]}.
    With -i smartctl looks first whether a SAS drive is ready; without, it starts the test on one that was stopped.
    """
    if kind not in ("short", "long"):
        raise ValueError(kind)
    try:
        code, output = await run_program(
            smartctl, "--json=o", "-n", "standby", "-i", "-t", kind, device, stderr=subprocess.DEVNULL, limit_s=limit_s
        )
    except TimeoutError:
        return {"status": STATUS_ERROR, "messages": [f"smartctl did not answer within {limit_s:g} s"]}
    except OSError as err:
        return {"status": STATUS_ERROR, "messages": [str(err)]}
    try:
        data = json.loads(output.decode(errors="replace"))
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if _asleep(data, code):
        return {"status": STATUS_STANDBY}
    if (answer := await _not_ready(device, data, code, sdparm)) is not None:
        return answer
    if code & (EXIT_COMMAND_FAILED | EXIT_OPEN_FAILED | 0x04):
        return {"status": STATUS_ERROR, "messages": _why(data) or [f"exit code {code}"]}
    return {"status": "started"}
