"""Reducing the smartctl JSON output."""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import ScriptMaker

from hddfancontrol_webui import smart
from hddfancontrol_webui.smart import read_smart, start_selftest, summarize, trend_values

ATA = {
    "model_name": "ST4000VN006-3CW104",
    "serial_number": "ZW627CWW",
    "firmware_version": "SC60",
    "user_capacity": {"bytes": 4000787030016},
    "smart_status": {"passed": True},
    "temperature": {"current": 38},
    "power_on_time": {"hours": 21034},
    "power_cycle_count": 61,
    "ata_smart_attributes": {
        "table": [
            {
                "id": 4,
                "name": "Start_Stop_Count",
                "value": 100,
                "worst": 100,
                "thresh": 20,
                "raw": {"value": 1234, "string": "1234"},
            },
            {
                "id": 5,
                "name": "Reallocated_Sector_Ct",
                "value": 100,
                "worst": 100,
                "thresh": 10,
                "raw": {"value": 0, "string": "0"},
            },
            {
                "id": 199,
                "name": "UDMA_CRC_Error_Count",
                "value": 200,
                "worst": 200,
                "thresh": 0,
                "raw": {"value": 3, "string": "3"},
            },
            {
                "id": 193,
                "name": "Load_Cycle_Count",
                "value": 99,
                "worst": 99,
                "thresh": 0,
                "raw": {"value": 4321, "string": "4321"},
            },
        ]
    },
}


def test_healthy_ata_with_crc_errors() -> None:
    """Counters are read, and CRC errors raise a warning."""
    summary = summarize(ATA, 0)
    assert summary["status"] == "warning"
    assert summary["warnings"] == ["crc_errors"]
    assert summary["reallocated_sectors"] == 0
    assert summary["start_stop_count"] == 1234
    assert summary["load_cycle_count"] == 4321
    assert summary["power_on_hours"] == 21034
    assert len(summary["attributes"]) == 4


# What smartctl calls the attributes that should stay at 0, by their number, and what the page is told.
ERRORS = {
    5: ("Reallocated_Sector_Ct", "reallocated_sectors"),
    10: ("Spin_Retry_Count", "spin_retries"),
    187: ("Reported_Uncorrect", "reported_uncorrectable"),
    196: ("Reallocated_Event_Count", "reallocation_events"),
    197: ("Current_Pending_Sector", "pending_sectors"),
    198: ("Offline_Uncorrectable", "offline_uncorrectable"),
    199: ("UDMA_CRC_Error_Count", "crc_errors"),
}


@pytest.mark.parametrize("wrong", [*ERRORS, 188])
def test_each_kind_of_error_is_told_by_its_own_name(wrong: int) -> None:
    """A pending sector is neither missed nor taken for a cable; Command_Timeout (188) counts nothing on many healthy drives."""
    names = {number: name for number, (name, _) in ERRORS.items()} | {188: "Command_Timeout"}
    table = [
        {"id": number, "name": name, "raw": {"value": count, "string": str(count)}}
        for number, name in names.items()
        for count in [1 if number == wrong else 0]
    ]
    summary = summarize({"smart_status": {"passed": True}, "ata_smart_attributes": {"table": table}}, 0)
    told = [ERRORS[wrong][1]] if wrong in ERRORS else []
    assert summary["warnings"] == told and summary["status"] == ("warning" if told else "ok")
    assert {key: summary[key] for _, key in ERRORS.values()} == {key: int([key] == told) for _, key in ERRORS.values()}
    assert None not in summary  # where one that is not watched would go


@pytest.mark.parametrize(
    ("number", "name", "value", "printed", "count"),
    [
        # Other numbers in the upper bytes: a Fujitsu MHV2060AT, a Hitachi IC25N060ATMR04, and a load cycle count with two.
        (5, "Reallocated_Sector_Ct", 8589934592000, "0 (2000 0)", 0),
        (196, "Reallocated_Event_Count", 434044928, "0 (0 6623)", 0),
        (5, "Reallocated_Sector_Ct", 1704074, "138 (0 26)", 138),
        (193, "Load_Cycle_Count", 281474976711890, "1234/65536", 1234),
        # Another meaning: an OCZ Vector 150, a Swissbit, a Phison, an SSD that smartctl does not know.
        (198, "Host_Reads_GiB", 4321, "4321", None),
        (199, "Host_Writes_GiB", 5432, "5432", None),
        (199, "Write_Sectors_Tot_Ct", 987654321, "987654321", None),
        (196, "Total_Spare_Block_Cnt", 430, "430", None),
        (197, "Not_In_Use", 3, "3", None),
        (10, "Unknown_SSD_Attribute", 7, "7", None),
        (193, "Power_Fail_Uncompl_Cnt", 2, "2", None),
        # The same one by another name.
        (5, "Reallocate_NAND_Blk_Cnt", 5, "5", 5),
        (5, "Retired_Block_Count", 6, "6", 6),
        (187, "Uncorrectable_Error_Cnt", 92, "92", 92),
        (199, "SATA_CRC_Error_Count", 2, "2", 2),
        # A Crucial MX500, whose 1 comes and goes; a BX500 or any other with more; and as an older smartctl called it.
        (197, "Current_Pending_ECC_Cnt", 1, "1", 0),
        (197, "Current_Pending_ECC_Cnt", 2, "2", 2),
        (197, "Bogus_Current_Pend_Sect", 1, "1", None),
        # Nothing printed, or not in digits: the value.
        (5, "Reallocated_Sector_Ct", 12, "", 12),
        (5, "Reallocated_Sector_Ct", 12, "0x00000000000c", 12),
    ],
)
def test_an_attribute_counts_what_smartctl_says(number: int, name: str, value: int, printed: str, count: int | None) -> None:
    """Drives use the numbers of the attributes as they like: smartctl knows many of them, by its drive database."""
    raw = {"value": value, "string": printed} if printed else {"value": value}
    summary = summarize(
        {"smart_status": {"passed": True}, "ata_smart_attributes": {"table": [{"id": number, "name": name, "raw": raw}]}}, 0
    )
    key = {193: "load_cycle_count"}.get(number) or ERRORS[number][1]
    assert summary.get(key) == count and (key in summary) is (count is not None)
    assert summary["warnings"] == ([key] if count and number != 193 else [])
    assert summary["attributes"][0]["raw"] == (printed or value)  # the table shows what smartctl prints, as ever


@pytest.mark.parametrize(("said", "shown"), [(57, 57), (0, None), (-127, None), (None, None)])
def test_the_highest_temperature_of_a_drive(said: int | None, shown: int | None) -> None:
    """A Crucial BX200 says 0 and an OCZ Vertex 2 says -127: they keep none."""
    sct = {} if said is None else {"ata_sct_status": {"temperature": {"lifetime_max": said}}}
    assert summarize({**ATA, **sct}, 0)["temp_lifetime_max"] == shown


@pytest.mark.parametrize(("rate", "rpm", "ssd"), [(7200, 7200, False), (0, None, True), (None, None, False)])
def test_whether_a_drive_is_an_ssd(rate: int | None, rpm: int | None, ssd: bool) -> None:
    """It says that it does not turn; an old hard drive may not say anything."""
    summary = summarize({**ATA, **({} if rate is None else {"rotation_rate": rate})}, 0)
    assert summary["rpm"] == rpm and summary["ssd"] is ssd


@pytest.mark.parametrize(("passed", "code"), [(False, 0), (True, 8), (None, 8)])
def test_a_drive_fails_when_it_says_so_or_smartctl_does(passed: bool | None, code: int) -> None:
    """Either is enough: the answer of the drive, or the bit of the exit status."""
    assert summarize({**ATA, "smart_status": {} if passed is None else {"passed": passed}}, code)["status"] == "failing"


@pytest.mark.parametrize("code", [0, 1, 2, 4, 64, 7])
def test_what_the_drive_said_counts_whatever_else_failed(code: int) -> None:
    """Some drives refuse one of the commands: the bits of the exit status say so, and all the rest is there all the same."""
    assert summarize(ATA, code)["status"] == "warning" and summarize(ATA, code)["reallocated_sectors"] == 0
    # A drive without a verdict of its own, as behind some USB enclosures, is no error either: nothing says that it failed.
    unjudged = {key: value for key, value in ATA.items() if key != "smart_status"}
    assert summarize(unjudged, code)["status"] == ("error" if code & 3 else "warning")


def test_two_attributes_that_fail_are_one_warning() -> None:
    """The page names each of them in the table; the reason is said once."""
    table = [
        {"id": number, "name": f"A{number}", "when_failed": "now", "raw": {"value": 0, "string": "0"}} for number in (1, 3)
    ]
    summary = summarize({"smart_status": {"passed": True}, "ata_smart_attributes": {"table": table}}, 0)
    assert summary["warnings"] == ["attribute_failed"] and [a["failed_now"] for a in summary["attributes"]] == [True, True]


def test_failing_drive() -> None:
    """A failed SMART status or a failed attribute means failing."""
    data = json.loads(json.dumps(ATA))
    data["smart_status"]["passed"] = False
    data["ata_smart_attributes"]["table"][1]["when_failed"] = "FAILING_NOW"
    summary = summarize(data, 8)
    assert summary["status"] == "failing"
    assert "attribute_failed" in summary["warnings"]


def test_nvme() -> None:
    """NVMe wear and media errors."""
    data = {
        "model_name": "Samsung 980",
        "smart_status": {"passed": True},
        "nvme_smart_health_information_log": {
            "percentage_used": 93,
            "media_errors": 2,
            "critical_warning": 0,
            "available_spare": 100,
        },
    }
    summary = summarize(data, 0)
    assert summary["warnings"] == ["worn_out", "media_errors"]
    assert summary["percentage_used"] == 93
    for used, errors, warnings in ((89, 0, []), (90, 0, ["worn_out"]), (0, 1, ["media_errors"])):
        log = {"percentage_used": used, "media_errors": errors, "critical_warning": 0}
        assert summarize({**data, "nvme_smart_health_information_log": log}, 0)["warnings"] == warnings
    # A log without one of them: nothing is said of it.
    assert summarize({**data, "nvme_smart_health_information_log": {"media_errors": 0}}, 0)["warnings"] == []
    # The drive warns by itself (too hot, spare blocks used up, read only), though its self-assessment passes.
    log = {"percentage_used": 3, "media_errors": 0, "critical_warning": 1, "available_spare": 100}
    warned = summarize({**data, "nvme_smart_health_information_log": log}, 0)
    assert warned["warnings"] == ["critical_warning"] and warned["status"] == "warning"


def sas(answer: str) -> dict[str, Any]:
    """What smartctl 7.5 gives for a SAS drive that does not take its first command, by the line of its text that says it."""
    lines = ["=== START OF INFORMATION SECTION ===", "Transport protocol:   SAS (SPL-4)", "", answer]
    lines.append("A mandatory SMART command failed: exiting. To continue, add one or more '-T permissive' options.")
    return {
        "smartctl": {"output": lines, "exit_status": 2},
        "device": {"protocol": "SCSI"},
        "model_name": "SEAGATE ST8000NM0075",
    }


# What smartctl 7.5 gives for a SAS hard drive with some years behind it.
SAS = {
    "device": {"name": "/dev/sdc", "type": "scsi", "protocol": "SCSI"},
    "scsi_model_name": "HP MB4000JVYZQ",
    "rotation_rate": 7200,
    "scsi_transport_protocol": {"name": "SAS (SPL-4)", "value": 6},
    "smart_status": {"passed": True},
    "temperature": {"current": 34, "drive_trip": 60},
    "power_on_time": {"hours": 63802, "minutes": 12},
    "scsi_start_stop_cycle_counter": {"accumulated_start_stop_cycles": 107, "accumulated_load_unload_cycles": 2227},
    "scsi_grown_defect_list": 773,
    "scsi_error_counter_log": {
        "read": {"total_errors_corrected": 543212, "total_uncorrected_errors": 3},
        "write": {"total_errors_corrected": 0, "total_uncorrected_errors": 1},
        "verify": {"total_errors_corrected": 12, "total_uncorrected_errors": 0},
    },
}


def test_the_counters_of_a_sas_drive() -> None:
    """It has no attributes: its grown defects are reallocated sectors, and its uncorrected errors those that it reported."""
    summary = summarize(SAS, 0)
    assert summary["status"] == "warning" and summary["warnings"] == ["reallocated_sectors", "reported_uncorrectable"]
    assert summary["reallocated_sectors"] == 773 and summary["reported_uncorrectable"] == 4
    assert summary["start_stop_count"] == 107 and summary["load_cycle_count"] == 2227 and summary["attributes"] == []
    assert trend_values(summary) == {
        "reallocated_sectors": 773.0,
        "reported_uncorrectable": 4.0,
        "power_on_hours": 63802.0,
    }
    clean = {**SAS, "scsi_grown_defect_list": 0, "scsi_error_counter_log": {"read": {"total_uncorrected_errors": 0}}}
    summary = summarize(clean, 0)
    assert summary["status"] == "ok" and summary["reallocated_sectors"] == summary["reported_uncorrectable"] == 0
    assert summarize({**clean, "scsi_grown_defect_list": 1}, 0)["warnings"] == ["reallocated_sectors"]
    for name, value in {"Fibre channel (FCP-2)": 0, "Parallel SCSI (SPI-4)": 1}.items():  # it answers for itself there too
        assert summarize({**SAS, "scsi_transport_protocol": {"name": name, "value": value}}, 0)["reallocated_sectors"] == 773
    # One that gives no log of its errors: nothing is said of them.
    summary = summarize({key: value for key, value in clean.items() if key != "scsi_error_counter_log"}, 0)
    assert "reported_uncorrectable" not in summary and summary["reallocated_sectors"] == 0


@pytest.mark.parametrize("transport", [None, {"name": "USB attached SCSI (UAS)", "value": 9}])
def test_the_zeros_of_an_enclosure_say_nothing(transport: dict[str, Any] | None) -> None:
    """Behind USB it is the enclosure that answers for a drive that it hides: no counter at all, and its risk stays unknown."""
    usb = {**SAS, "scsi_grown_defect_list": 0, "scsi_transport_protocol": transport}
    if transport is None:
        del usb["scsi_transport_protocol"]
    summary = summarize(usb, 0)
    assert summary["status"] == "ok" and not {"reallocated_sectors", "reported_uncorrectable", "load_cycle_count"} & set(
        summary
    )


@pytest.mark.parametrize(
    ("rpm", "used", "wear", "warnings"), [(0, 5, 5, []), (0, 89, 89, []), (0, 90, 90, ["worn_out"]), (10000, 0, None, [])]
)
def test_the_wear_of_a_sas_ssd(rpm: int, used: int, wear: int | None, warnings: list[str]) -> None:
    """Told like that of an NVMe drive; a hard drive that answers 0 is no SSD as good as new."""
    clean = {**SAS, "scsi_grown_defect_list": 0, "scsi_error_counter_log": {}, "rotation_rate": rpm}
    summary = summarize({**clean, "scsi_percentage_used_endurance_indicator": used}, 0)
    assert summary.get("percentage_used") == wear and summary["warnings"] == warnings


@pytest.mark.parametrize(
    ("value", "result", "passed"),
    [
        (0, "Completed", True),
        (1, "Aborted (by user command)", None),
        (2, "Aborted (device reset ?)", None),
        (3, "Unknown error, incomplete", False),
        (5, "Failed in first segment", False),
        (7, "Failed in segment", False),
        (8, "Unknown self test result", None),  # no meaning is given to it
        (15, "Self test in progress ...", None),
    ],
)
def test_the_self_test_of_a_sas_drive(value: int, result: str, passed: bool | None) -> None:
    """The newest one of its log; one that failed is a warning, as for the other drives."""
    test: dict[str, Any] = {"code": {"value": 2, "string": "Background long"}, "result": {"value": value, "string": result}}
    test |= {"self_test_in_progress": True} if value == 15 else {"power_on_time": {"hours": 21000}}
    older = {"code": {"value": 1, "string": "Background short"}, "result": {"value": 5, "string": "Failed in first segment"}}
    clean = {**SAS, "scsi_grown_defect_list": 0, "scsi_error_counter_log": {}}
    summary = summarize({**clean, "scsi_self_test_0": test, "scsi_self_test_1": older}, 0)
    assert summary["selftest"] == {
        "type": "Background long",
        "result": result,
        "passed": passed,
        "hours": None if value == 15 else 21000,
        "running": value == 15,
    }
    assert summary["testing"] is (value == 15) and summary["warnings"] == (["selftest_failed"] if passed is False else [])


NOT_READY = "device is NOT READY (e.g. spun down, busy)"


@pytest.mark.parametrize(
    ("said", "reason", "answer"),
    [
        (NOT_READY, "Logical unit not ready, initializing command required", {"status": "standby"}),
        ("device becoming ready (wait)", "Logical unit is in process of becoming ready", {"status": "standby"}),
        (NOT_READY, "", {"status": "standby"}),  # ready by now
        (NOT_READY, None, {"status": "standby"}),  # no sdparm
        (
            NOT_READY,
            "Logical unit not ready, manual intervention required",
            {"status": "error", "messages": ["Logical unit not ready, manual intervention required"]},
        ),
    ],
)
async def test_a_sas_drive_that_is_not_ready(
    make_script: ScriptMaker, said: str, reason: str | None, answer: dict[str, Any]
) -> None:
    """hd-idle stops a SAS drive: smartctl says only that it is not ready, as of one that cannot start, and sdparm which it is.

    It was an error for smartctl, so each reading of a sleeping drive was an
    alert without a reason, and a self-test was started on it.
    """
    body = "assert '-n' in sys.argv and ('-a' in sys.argv or '-i' in sys.argv), sys.argv\n"
    smartctl = make_script("smartctl", f"{body}print({json.dumps(sas(said))!r}); sys.exit(2)")
    sense = f"Fixed format, current; Sense key: Not Ready\\nAdditional sense: {reason}\\nNot ready" if reason else "Ready"
    sdparm = "/nonexistent/sdparm"
    if reason is not None:
        sdparm = make_script(
            "sdparm",
            "assert sys.argv[1:] == ['-v', '--command=ready', '/dev/sda'], sys.argv\n"
            f"print('{sense}', file=sys.stderr); sys.exit({2 if reason else 0})",
        )
    assert await read_smart("/dev/sda", smartctl, sdparm=sdparm) == answer
    assert await start_selftest("/dev/sda", "short", smartctl, sdparm=sdparm) == answer


async def test_a_sas_drive_whose_sdparm_hangs(make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """It answered smartctl and does not answer now: that is no sleep."""
    monkeypatch.setattr(smart, "SDPARM_TIMEOUT", 0.2)
    smartctl = make_script("smartctl", f"print({json.dumps(sas(NOT_READY))!r}); sys.exit(2)")
    answer = await read_smart("/dev/sda", smartctl, sdparm=make_script("sdparm", "time.sleep(30)"))
    assert answer == {"status": "error", "messages": ["sdparm did not answer within 0.2 s"]}


def test_standby_and_errors() -> None:
    """A sleeping drive is reported as such; other failures keep their messages."""
    asleep = {"smartctl": {"messages": [{"string": "Device is in STANDBY mode, exit(2)", "severity": "information"}]}}
    assert summarize(asleep, 2) == {"status": "standby"}
    missing = {"smartctl": {"messages": [{"string": "Smartctl open device: /dev/x failed: No such device"}]}}
    assert summarize(missing, 2)["status"] == "error"
    # A device whose type smartctl cannot tell (status 1): nothing was read, so it is not a healthy drive.
    unknown = {"smartctl": {"messages": [{"string": "/dev/sdb: Unknown USB bridge [0x1234:0x5678]", "severity": "error"}]}}
    assert summarize(unknown, 1) == {"status": "error", "messages": ["/dev/sdb: Unknown USB bridge [0x1234:0x5678]"]}
    # A SAS drive in a low power condition says so in its own words, and what fails on one is in the text alone.
    # "STANDBY (OS)" is one that Linux has suspended (smartctl 8.0).
    for mode in ("LOW POWER", "STANDBY_Y BY TIMER", "STANDBY BY COMMAND", "STANDBY (OS)"):
        assert summarize({"smartctl": {"messages": [{"string": f"Device is in {mode} mode, exit(2)"}]}}, 2) == {
            "status": "standby"
        }
    failed = "device Test Unit Ready  [medium or hardware error (serious)]"
    assert summarize(sas(failed), 2) == {"status": "error", "messages": [failed]}


async def test_read_smart(make_script: ScriptMaker) -> None:
    """smartctl runs with -n standby and its JSON is summarized."""
    smartctl = make_script(
        "smartctl",
        "assert sys.argv[1:7] == ['--json=o', '-a', '-l', 'scttemp', '-n', 'standby'], sys.argv\n"
        f"print({json.dumps(ATA)!r})",
    )
    good = await read_smart("/dev/sda", smartctl)
    assert good["model"] == "ST4000VN006-3CW104"
    for program in (make_script("bad", "print('nope')"), make_script("list", "print('[]')"), "/nonexistent/smartctl"):
        result = await read_smart("/dev/sda", program)
        assert result["status"] == "error"
    # A byte that is no text, in what a drive says of itself, does not hide the rest.
    text = json.dumps({**ATA, "smartctl": {"output": ["Vendor: ?"]}}).encode().replace(b"?", b"\xff")
    odd = await read_smart("/dev/sda", make_script("odd", f"sys.stdout.buffer.write({text!r})"))
    assert odd["status"] == good["status"] and odd["model"] == good["model"]
    hung = await read_smart("/dev/sda", make_script("hung", "time.sleep(30)"), limit_s=0.2)
    assert hung["status"] == "error" and "did not answer" in hung["messages"][0]


def test_drive_identity() -> None:
    """Family, speed, form factor, link and the temperature limits the drive reports."""
    data = {
        **ATA,
        "model_family": "Seagate IronWolf",
        "rotation_rate": 5400,
        "form_factor": {"name": "3.5 inches"},
        "device": {"protocol": "ATA"},
        "interface_speed": {"max": {"string": "6.0 Gb/s"}, "current": {"string": "3.0 Gb/s"}},
        "ata_sct_status": {"temperature": {"op_limit_max": 70, "lifetime_max": 52}},
    }
    summary = summarize(data, 0)
    assert summary["family"] == "Seagate IronWolf" and summary["rpm"] == 5400
    assert (summary["link_max"], summary["link_now"], summary["protocol"]) == ("6.0 Gb/s", "3.0 Gb/s", "ATA")
    assert (summary["temp_limit"], summary["temp_lifetime_max"]) == (70, 52)
    history = {**data, "ata_sct_temperature_history": {"temperature": {"op_limit_max": 60}}}
    assert summarize(history, 0)["temp_limit"] == 60
    plain = {**ATA, "temperature": {"current": 30, "op_limit_max": 55}}
    assert summarize(plain, 0)["temp_limit"] == 55
    assert summary["catalog"] == {"brand": "Seagate", "line": "IronWolf", "use": "nas", "recording": "CMR"}
    ssd = summarize({**ATA, "rotation_rate": 0}, 0)
    assert ssd["rpm"] is None and ssd["catalog"]["use"] == "ssd"


def test_attribute_failed_in_the_past_is_not_a_warning() -> None:
    """An attribute under its threshold in the past only is listed, without a warning; now is a warning."""
    from hddfancontrol_webui.smart import failed_now

    data = json.loads(json.dumps(ATA))
    data["ata_smart_attributes"]["table"][1]["when_failed"] = "past"
    summary = summarize(data, 0)
    name = data["ata_smart_attributes"]["table"][1]["name"]
    assert "attribute_failed" not in summary["warnings"]
    assert summary["failed_past"] == [name]
    assert summary["attributes"][1]["failed_now"] is False
    data["ata_smart_attributes"]["table"][1]["when_failed"] = "now"
    summary = summarize(data, 0)
    assert "attribute_failed" in summary["warnings"] and summary["failed_past"] == []
    assert [failed_now(w) for w in ("", None, "past", "In_the_past", "now", "FAILING_NOW")] == [
        False,
        False,
        False,
        False,
        True,
        True,
    ]


def test_selftest_log() -> None:
    """The newest self-test of an ATA or NVMe drive; a failed one is a warning."""
    data = json.loads(json.dumps(ATA))
    data["ata_smart_self_test_log"] = {
        "standard": {
            "table": [
                {
                    "type": {"string": "Extended offline"},
                    "status": {"value": 7, "string": "Completed: read failure"},
                    "lifetime_hours": 21000,
                },
                {
                    "type": {"string": "Short offline"},
                    "status": {"value": 0, "string": "Completed without error", "passed": True},
                },
            ]
        }
    }
    data["ata_smart_data"] = {"self_test": {"status": {"value": 249, "remaining_percent": 90}}}
    summary = summarize(data, 0)
    assert summary["selftest"] == {
        "type": "Extended offline",
        "result": "Completed: read failure",
        "passed": False,
        "hours": 21000,
        "running": True,
    }
    assert "selftest_failed" in summary["warnings"]
    nvme = {
        "smart_status": {"passed": True},
        "nvme_self_test_log": {
            "current_self_test_operation": {"value": 0},
            "table": [
                {
                    "self_test_code": {"string": "Short"},
                    "self_test_result": {"value": 0, "string": "Completed without error"},
                    "power_on_hours": 5,
                }
            ],
        },
    }
    assert summarize(nvme, 0)["selftest"] == {
        "type": "Short",
        "result": "Completed without error",
        "passed": True,
        "hours": 5,
        "running": False,
    }
    nvme["nvme_self_test_log"]["table"][0]["self_test_result"]["value"] = 1
    assert summarize(nvme, 0)["selftest"]["passed"] is None  # aborted: says nothing
    nvme["nvme_self_test_log"]["table"][0]["self_test_result"]["value"] = 7
    assert summarize(nvme, 0)["selftest"]["passed"] is False
    assert "selftest" not in summarize({"smart_status": {"passed": True}}, 0)


def test_a_self_test_under_way() -> None:
    """Told for ATA (also the first test of a drive, with no log yet), SAS and NVMe drives, as smartctl 7.5 says it."""
    passed = {"smart_status": {"passed": True}}
    ata: dict[str, Any] = {**passed, "ata_smart_self_test_log": {"standard": {"revision": 1, "count": 0}}}
    ata["ata_smart_data"] = {"self_test": {"status": {"value": 0, "string": "completed without error", "passed": True}}}
    assert summarize(ata, 0)["testing"] is False
    ata["ata_smart_data"]["self_test"]["status"] = {"value": 249, "string": "in progress", "remaining_percent": 90}
    summary = summarize(ata, 0)
    assert summary["testing"] is True and "selftest" not in summary
    done = {"code": {"value": 1}, "result": {"value": 0, "string": "Completed"}, "power_on_time": {"hours": 5}}
    running = {
        "code": {"value": 2},
        "result": {"value": 15, "string": "Self test in progress ..."},
        "self_test_in_progress": True,
    }
    assert summarize({**passed, "scsi_self_test_0": done}, 0)["testing"] is False
    assert summarize({**passed, "scsi_self_test_0": running, "scsi_self_test_1": done}, 0)["testing"] is True
    for under_way in (False, True):  # as smartctl 8.0 also says it, whatever the log has
        status = {"in_progress": under_way, **({"completion_percent": 10} if under_way else {})}
        assert summarize({**passed, "scsi_self_test_0": done, "scsi_self_test_status": status}, 0)["testing"] is under_way
    for operation, testing in ((0, False), (1, True), (2, True)):
        nvme = {**passed, "nvme_self_test_log": {"current_self_test_operation": {"value": operation}}}
        assert summarize(nvme, 0)["testing"] is testing
    assert "testing" not in summarize({"smartctl": {"messages": [{"string": "Device is in STANDBY mode"}]}}, 2)


async def test_start_selftest(make_script: ScriptMaker) -> None:
    """A self-test starts, a sleeping drive is left alone, a failure is reported."""
    ok = make_script("st-ok", "print('{}')")
    assert await start_selftest("/dev/sda", "short", ok) == {"status": "started"}
    asleep = make_script(
        "st-sleep",
        "import json; print(json.dumps({'smartctl': {'messages': [{'string': 'Device is in STANDBY mode'}]}})); sys.exit(2)",
    )
    assert await start_selftest("/dev/sda", "long", asleep) == {"status": "standby"}
    broken = make_script("st-bad", "print('nope'); sys.exit(4)")
    assert (await start_selftest("/dev/sda", "short", broken))["status"] == "error"
    unknown = make_script("st-usb", "print('{}'); sys.exit(1)")
    assert await start_selftest("/dev/sda", "short", unknown) == {"status": "error", "messages": ["exit code 1"]}
    assert (await start_selftest("/dev/sda", "short", "/nonexistent/smartctl"))["status"] == "error"
    hung = make_script("st-hung", "time.sleep(30)")
    assert (await start_selftest("/dev/sda", "short", hung, limit_s=0.2))["status"] == "error"
    with pytest.raises(ValueError):
        await start_selftest("/dev/sda", "conveyance", ok)


@pytest.mark.parametrize(
    ("value", "passed"), [(7, False), (0x79, False), (0x30, False), (0x10, None), (0xF9, None), (0, None)]
)
def test_ata_selftest_status_byte(value: int, passed: bool | None) -> None:
    """Without "passed", the result is read from the status byte (high nibble) or a bare result."""
    data = json.loads(json.dumps(ATA))
    data["ata_smart_self_test_log"] = {
        "standard": {"table": [{"type": {"string": "Short offline"}, "status": {"value": value}}]}
    }
    assert summarize(data, 0)["selftest"]["passed"] is passed


def test_trend_values() -> None:
    """Only the numbers of TREND_KEYS go to the trend: never a missing value, a flag or text."""
    summary = {
        "pending_sectors": 2,
        "power_on_hours": 12.5,
        "media_errors": None,
        "crc_errors": True,
        "model": "X",
        "available_spare": "9",
    }
    assert trend_values(summary) == {"pending_sectors": 2.0, "power_on_hours": 12.5}
