"""Read the SMART data of the drives with smartctl, without waking them.

smartctl runs with ``-n standby``: a drive that sleeps is not read, and its
last data stays as it was. The JSON output (``-j``) is reduced to what the
web UI shows, plus the attribute table for the details.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from .const import SMARTCTL_BIN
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
NVME_WEAR_WARNING = 90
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

# Bits of the smartctl exit status. The first is also what it gives for a device
# whose type it cannot tell, as behind many USB bridges: it read nothing then.
EXIT_COMMAND_FAILED = 0x01
EXIT_OPEN_FAILED = 0x02
EXIT_SMART_FAILING = 0x08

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
        or bool(nvme.get("current_self_test_operation", {}).get("value"))
    )


# ---------------------------
#   _selftest
# ---------------------------
# Results of an ATA self-test that mean the drive failed it; NVMe the same.
ATA_TEST_FAILED = range(3, 9)
NVME_TEST_FAILED = (5, 6, 7)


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
    return None


# ---------------------------
#   summarize
# ---------------------------
def summarize(data: dict[str, Any], exit_code: int) -> dict[str, Any]:
    """Reduce the JSON of 'smartctl -j -a -l scttemp' to what the web UI shows."""
    messages = _messages(data)
    if exit_code & (EXIT_COMMAND_FAILED | EXIT_OPEN_FAILED) and "smart_status" not in data:
        if exit_code & EXIT_OPEN_FAILED and any("STANDBY" in m.upper() or "SLEEP" in m.upper() for m in messages):
            return {"status": STATUS_STANDBY}
        return {"status": STATUS_ERROR, "messages": messages}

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
        form_factor=data.get("form_factor", {}).get("name", ""),
        protocol=data.get("device", {}).get("protocol", ""),
        link_max=speed.get("max", {}).get("string", ""),
        link_now=speed.get("current", {}).get("string", ""),
        temp_limit=limits.get("op_limit_max", sct.get("op_limit_max", data.get("temperature", {}).get("op_limit_max"))),
        temp_lifetime_max=sct.get("lifetime_max"),
        catalog=lookup(summary["model"], None if rpm is None else rpm > 0),
    )
    for attribute in data.get("ata_smart_attributes", {}).get("table", []):
        attr_id = attribute.get("id")
        raw = attribute.get("raw", {}).get("value")
        summary["attributes"].append(
            {
                "id": attr_id,
                "name": attribute.get("name", ""),
                "value": attribute.get("value"),
                "worst": attribute.get("worst"),
                "thresh": attribute.get("thresh"),
                "raw": attribute.get("raw", {}).get("string", raw),
                "failed": attribute.get("when_failed", ""),
                "failed_now": failed_now(attribute.get("when_failed")),
            }
        )
        if attr_id in WATCHED_ATTRIBUTES:
            summary[WATCHED_ATTRIBUTES[attr_id]] = raw
            if isinstance(raw, int) and raw > 0:
                summary["warnings"].append(WATCHED_ATTRIBUTES[attr_id])
        elif attr_id in COUNTERS:
            summary[COUNTERS[attr_id]] = raw
        if failed_now(attribute.get("when_failed")):
            summary["warnings"].append("attribute_failed")
        elif attribute.get("when_failed"):
            summary["failed_past"].append(attribute.get("name") or str(attr_id))

    test = _selftest(data)
    if test is not None:
        summary["selftest"] = test
        if test["passed"] is False:
            summary["warnings"].append("selftest_failed")

    nvme = data.get("nvme_smart_health_information_log")
    if isinstance(nvme, dict):
        for key in ("percentage_used", "available_spare", "media_errors", "critical_warning", "unsafe_shutdowns"):
            summary[key] = nvme.get(key)
        if (nvme.get("percentage_used") or 0) >= NVME_WEAR_WARNING:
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
#   read_smart
# ---------------------------
async def read_smart(device: str, smartctl: str = SMARTCTL_BIN, limit_s: float = SMARTCTL_TIMEOUT) -> dict[str, Any]:
    """Run smartctl on a drive and summarize what it says. It gets limit_s seconds."""
    try:
        proc = await asyncio.create_subprocess_exec(
            smartctl,
            "-j",
            "-a",
            # SCT status (the highest temperature it has seen) and history (the limits it is made for).
            "-l",
            "scttemp",
            "-n",
            "standby",
            device,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as err:
        return {"status": STATUS_ERROR, "messages": [str(err)]}
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), limit_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        # A process stuck in the kernel dies only when its I/O returns: do not wait for it.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 5)
        return {"status": STATUS_ERROR, "messages": [f"smartctl did not answer within {limit_s:g} s"]}
    try:
        data = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"status": STATUS_ERROR, "messages": ["smartctl gave no JSON"]}
    if not isinstance(data, dict):
        return {"status": STATUS_ERROR, "messages": ["smartctl gave no JSON"]}
    return summarize(data, proc.returncode or 0)


# ---------------------------
#   start_selftest
# ---------------------------
async def start_selftest(device: str, kind: str, smartctl: str = SMARTCTL_BIN, limit_s: float = 60.0) -> dict[str, Any]:
    """Start a "short" or "long" self-test, unless the drive sleeps. The drive runs it by itself.

    Returns {"status": "started"}, {"status": "standby"}, or {"status": "error", "messages": [...]}.
    """
    if kind not in ("short", "long"):
        raise ValueError(kind)
    try:
        proc = await asyncio.create_subprocess_exec(
            smartctl,
            "-j",
            "-n",
            "standby",
            "-t",
            kind,
            device,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as err:
        return {"status": STATUS_ERROR, "messages": [str(err)]}
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), limit_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return {"status": STATUS_ERROR, "messages": [f"smartctl did not answer within {limit_s:g} s"]}
    try:
        data = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = {}
    messages = _messages(data) if isinstance(data, dict) else []
    code = proc.returncode or 0
    if code & EXIT_OPEN_FAILED and any("STANDBY" in m.upper() or "SLEEP" in m.upper() for m in messages):
        return {"status": STATUS_STANDBY}
    if code & (EXIT_COMMAND_FAILED | EXIT_OPEN_FAILED | 0x04):
        return {"status": STATUS_ERROR, "messages": messages or [f"exit code {code}"]}
    return {"status": "started"}
