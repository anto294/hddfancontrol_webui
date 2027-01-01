"""The release workflow and the bare metal package: pinned build tools, a token only where it is needed."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from hddfancontrol_webui.checks import MESSAGES
from hddfancontrol_webui.const import DEFAULT_PORT

ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
BUILD_REQUIREMENTS = ROOT / "packaging" / "build-requirements.txt"
RUNTIME_REQUIREMENTS = ROOT / "packaging" / "requirements.txt"
INSTALL = ROOT / "packaging" / "install.sh"


# ---------------------------
#   _steps
# ---------------------------
def _steps(workflow: str) -> dict[str, str]:
    """The text of each step of a workflow, by its name."""
    parts = re.split(r"^      - name: ", workflow, flags=re.MULTILINE)
    return {part.split("\n", 1)[0].strip(): part for part in parts[1:]}


# ---------------------------
#   _requirements
# ---------------------------
def _requirements(path: Path) -> dict[str, list[str]]:
    """Each requirement of a hashed requirements file with its hashes."""
    text = re.sub(r"\\\n\s*", " ", path.read_text(encoding="utf-8"))
    result = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            spec, *options = line.split()
            result[spec] = [option for option in options if option.startswith("--hash=sha256:")]
    return result


def test_build_tools_are_pinned_with_hashes() -> None:
    """Every build tool has an exact version and at least one sha256: a new release of one cannot change the wheel."""
    requirements = _requirements(BUILD_REQUIREMENTS)
    assert {spec.split("==")[0].lower().replace("_", "-") for spec in requirements} >= {
        "build",
        "packaging",
        "pyproject-hooks",
        "setuptools",
    }
    for spec, hashes in requirements.items():
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", spec), spec
        assert hashes and all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", h) for h in hashes), spec


def test_release_builds_without_fetching_and_keeps_the_token_to_the_upload() -> None:
    """The wheel is built from the hashed tools only, and the write token reaches the upload step alone."""
    workflow = RELEASE.read_text(encoding="utf-8")
    steps = _steps(workflow)
    build = steps["Build the wheel"]
    assert "--require-hashes" in build and "packaging/build-requirements.txt" in build
    assert "--no-isolation" in build and "--upgrade build" not in build
    assert "persist-credentials: false" in steps["Check out the release tag"]
    holders = [name for name, text in steps.items() if "GH_TOKEN" in text]
    assert holders == ["Attach to the release"]
    jobs_header = workflow.split("    steps:", 1)[0]
    assert "GH_TOKEN" not in jobs_header


def test_no_checkout_leaves_a_token_to_the_steps_after_it() -> None:
    """No workflow needs git with a token: a tool that a later step runs finds none in the working tree."""
    checkouts = {}
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for number, step in enumerate(re.split(r"^      - ", path.read_text(encoding="utf-8"), flags=re.MULTILINE)):
            if "uses: actions/checkout@" in step:
                checkouts[f"{path.name}, step {number}"] = "\n          persist-credentials: false\n" in step
    assert len(checkouts) >= 9
    assert [where for where, closed in checkouts.items() if not closed] == []


def test_runtime_dependencies_are_pinned_with_hashes_within_pyproject() -> None:
    """Every runtime dependency of the bare metal package has an exact version and a hash; aiohttp stays in pyproject's range."""
    from packaging.requirements import Requirement
    from packaging.version import Version

    requirements = _requirements(RUNTIME_REQUIREMENTS)
    names = {spec.split("==")[0].lower().replace("_", "-") for spec in requirements}
    assert names >= {
        "aiohttp",
        "aiohappyeyeballs",
        "aiosignal",
        "attrs",
        "frozenlist",
        "multidict",
        "propcache",
        "yarl",
        "idna",
    }
    for spec, hashes in requirements.items():
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", spec), spec
        assert len(hashes) >= 1 and all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", h) for h in hashes), spec
    declared = re.search(r'dependencies = \["(aiohttp[^"]*)"\]', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert declared is not None
    pinned = next(spec for spec in requirements if spec.startswith("aiohttp=="))
    assert Version(pinned.split("==")[1]) in Requirement(declared.group(1)).specifier


def test_the_tarball_carries_the_dependencies_and_install_uses_only_them() -> None:
    """The release puts the hashed wheels in the tarball; install.sh installs from them alone, never from PyPI."""
    steps = _steps(RELEASE.read_text(encoding="utf-8"))
    download = steps["Download the Python dependencies"]
    assert "pip download" in download and "--require-hashes" in download and "packaging/requirements.txt" in download
    assert "--platform any" in download and "--only-binary :all:" in download
    pack = steps["Pack the tarball"]
    assert "wheels" in pack and "packaging/requirements.txt" in pack
    script = re.sub(r"\\\n\s*", " ", INSTALL.read_text(encoding="utf-8"))  # continued lines as one
    installs = [line for line in script.splitlines() if '/pip" install' in line]
    assert installs and all("--no-index" in line for line in installs)
    assert any("--require-hashes" in line and "requirements.txt" in line for line in installs)


def test_a_newer_python_does_not_stop_the_service() -> None:
    """The packages were in the venv, in a folder named after its Python: after an upgrade of the distribution nothing found them."""
    script = re.sub(r"\\\n\s*", " ", INSTALL.read_text(encoding="utf-8"))
    installs = [line for line in script.splitlines() if '/pip" install' in line]
    assert len(installs) == 2 and all('--target "$PREFIX/lib"' in line for line in installs)
    assert 'rm -rf "$PREFIX/venv" "${PREFIX:?}/lib"\n' in script  # an update mixes nothing
    unit = (ROOT / "packaging" / "hddfancontrol-webui.service").read_text(encoding="utf-8").splitlines()
    assert "Environment=PYTHONPATH=/opt/hddfancontrol-webui/lib" in unit
    assert "ExecStart=/opt/hddfancontrol-webui/venv/bin/python3 -P -m hddfancontrol_webui" in unit


def test_the_gateway_can_read_what_is_installed() -> None:
    """With umask 027 or 077 the program was root's alone: the gateway could not start, and there was no web UI."""
    script = INSTALL.read_text(encoding="utf-8")
    assert script.index("\numask 022\n") < script.index("install -d") and script.count("umask 0") == 1
    assert 'install -m 0600 "$HERE/env.example" "$ETC/env"' in script  # it may hold a password


def test_install_takes_a_newer_python_next_to_an_old_one(tmp_path: Path) -> None:
    """RHEL 9 has Python 3.9 as python3, and newer ones as packages of their own: the first that is new enough is used."""
    script = INSTALL.read_text(encoding="utf-8")
    part = script[script.index('python=""\n') : script.index('"$python" -c \'import venv')]
    program = 'die() { echo "error: $*"; exit 1; }\n' + part + 'echo "$python"\n'

    def found(**versions: str) -> str:
        folder = tmp_path / "-".join(versions)
        folder.mkdir()
        for name, code in versions.items():
            file = folder / name.replace("_", ".")
            file.write_text(f"#!/bin/sh\nexit {code}\n")
            file.chmod(0o755)
        return subprocess.run(["/bin/sh", "-c", program], env={"PATH": str(folder)}, capture_output=True, text=True).stdout

    assert found(python3="0", python3_12="0") == "python3\n"
    assert found(python3="1", python3_11="0", python3_12="0") == "python3.12\n"
    assert found(python3_11="0") == "python3.11\n"
    assert found(python3="1", python3_9="0").startswith("error: Python 3.11 or later is needed")


def test_the_user_is_removed_only_with_its_files() -> None:
    """--uninstall keeps the user with the data it owns; --purge deletes the data first, then the user.

    A user removed while $DATA/web stays would leave its files to an
    orphan UID, which a system account made later could receive.
    """
    script = INSTALL.read_text(encoding="utf-8")
    uninstall = script.split("uninstall() {", 1)[1].split("\n}\n", 1)[0]
    assert "userdel" not in uninstall
    purge = script.split("    --purge)", 1)[1].split(";;", 1)[0]
    assert "userdel" in purge and purge.index('rm -rf "$ETC" "$DATA"') < purge.index("userdel")
    keep = script.split("    --uninstall)", 1)[1].split(";;", 1)[0]
    assert "userdel" not in keep


def test_the_health_check_asks_where_the_web_ui_listens(tmp_path: Path) -> None:
    """With an address of the host in WEBUI_HOST the container was unhealthy for ever: only 127.0.0.1 was asked."""
    found = re.search(
        r"^HEALTHCHECK .*\\\n\s*CMD (\[.*\])$", (ROOT / "Dockerfile").read_text(encoding="utf-8"), flags=re.MULTILINE
    )
    assert found is not None
    wget = tmp_path / "wget"
    wget.write_text('#!/bin/sh\nfor last; do :; done\necho "$last"\n')
    wget.chmod(0o755)
    for environment, url in (
        ({}, "http://127.0.0.1:28462/healthz"),
        ({"WEBUI_HOST": "0.0.0.0", "WEBUI_PORT": "8080"}, "http://127.0.0.1:8080/healthz"),
        ({"WEBUI_HOST": "::"}, "http://127.0.0.1:28462/healthz"),
        ({"WEBUI_HOST": "192.168.1.5"}, "http://192.168.1.5:28462/healthz"),
        ({"WEBUI_HOST": "fd00::5"}, "http://[fd00::5]:28462/healthz"),
        ({"WEBUI_HOST": '"fd00::5"', "WEBUI_PORT": "'8080'"}, "http://[fd00::5]:8080/healthz"),  # from a list in the YAML
        ({"WEBUI_HOST": '""', "WEBUI_PORT": '"" '}, "http://127.0.0.1:28462/healthz"),
    ):
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", **environment}
        assert subprocess.run(json.loads(found[1]), env=env, capture_output=True, text=True, check=True).stdout.strip() == url


def test_the_patch_of_hd_idle_reaches_the_build() -> None:
    """The Dockerfile applies the change to hd-idle and runs its tests; .dockerignore, which leaves all out, lets it in."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    stage = dockerfile.split(" AS hdidle\n")[1].split("\nFROM ")[0]
    assert "COPY packaging/hd-idle.patch /\n" in stage
    assert stage.index("git rev-parse HEAD") < stage.index("git apply /hd-idle.patch") < stage.index("go test ./diskstats")
    assert stage.index("go test ./diskstats") < stage.index("go build")
    assert "!packaging/hd-idle.patch" in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    patch = (ROOT / "packaging" / "hd-idle.patch").read_text(encoding="utf-8")
    assert "diskstats/snapshot.go" in patch and "diskstats/disks_test.go" in patch


def test_the_patch_of_hddfancontrol_reaches_the_build() -> None:
    """The Dockerfile applies the change to hddfancontrol, or it would end whenever a SAS drive sleeps."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    stage = dockerfile.split(" AS hddfancontrol\n")[1].split("\nFROM ")[0]
    assert "COPY packaging/hddfancontrol.patch /\n" in stage
    assert stage.index("git rev-parse HEAD") < stage.index("git apply /hddfancontrol.patch") < stage.index("cargo build")
    assert "!packaging/hddfancontrol.patch" in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    patch = (ROOT / "packaging" / "hddfancontrol.patch").read_text(encoding="utf-8")
    assert re.findall(r"^\+\+\+ b/(.+)$", patch, flags=re.MULTILINE) == ["src/device/drive.rs"]
    version = re.search(r"^ARG HDDFANCONTROL_VERSION=(.+)$", dockerfile, flags=re.MULTILINE)
    assert version is not None and f"A change to hddfancontrol {version[1]} " in patch


def test_upstream_watches_every_pinned_program() -> None:
    """upstream.yml checks hddfancontrol, hd-idle and sdparm, the three programs the Dockerfile pins by hand."""
    workflow = (ROOT / ".github" / "workflows" / "upstream.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    pinned = [arg for arg in re.findall(r"^ARG ([A-Z]+_VERSION)=", dockerfile, flags=re.MULTILINE) if arg != "APP_VERSION"]
    assert len(pinned) == 3
    for arg in pinned:
        assert arg in workflow, arg
    assert "SDPARM_SHA256" in workflow and "sources.debian.org/api/src/sdparm" in workflow


def test_the_labels_of_a_release_say_its_whole_version() -> None:
    """metadata-action takes the version from the tag with the highest priority: that of the release, never X.Y or latest."""
    workflow = (ROOT / ".github" / "workflows" / "docker.yml").read_text(encoding="utf-8")
    lines = re.findall(r"^ +(type=.+)$", _steps(workflow)["Tags and labels"], flags=re.MULTILINE)
    tags = [dict(part.split("=", 1) for part in line.split(",")) for line in lines]
    released = [tag for tag in tags if "github.event_name == 'release'" in tag["enable"]]
    assert sorted(tag["type"] for tag in released) == ["raw", "raw", "semver"]
    # Without a priority of its own, a tag has that of its type in the action.
    default = {"raw": "200", "semver": "900"}
    first = max(released, key=lambda tag: int(tag.get("priority", default[tag["type"]])))
    assert first.get("value") == "${{ github.event.release.tag_name }}"


def test_the_installer_names_the_other_services_that_drive_fans(tmp_path: Path) -> None:
    """One that runs gets a warning with how to turn it off; the others are not named. It never stops the installation."""
    script = INSTALL.read_text(encoding="utf-8")
    part = script[script.index("# Two programs that write the same fans") : script.index('say "Settings: ')]
    systemctl = tmp_path / "systemctl"
    systemctl.write_text('#!/bin/sh\n[ "$*" = "is-active --quiet $RUNS.service" ]\n')
    systemctl.chmod(0o755)

    def said(runs: str) -> str:
        program = "set -eu\nsay() { printf '%s\\n' \"$*\"; }\n" + part + 'say "end"\n'
        environment = {"PATH": f"{tmp_path}:/usr/bin:/bin", "RUNS": runs}
        return subprocess.run(["sh", "-c", program], env=environment, capture_output=True, text=True, check=True).stdout

    assert said("nothing") == "end\n"
    for name in ("fancontrol", "hddfancontrol", "coolercontrold", "fan2go", "thinkfan"):
        lines = said(name).splitlines()
        assert len(lines) == 3 and f"the service {name} is running" in lines[0]
        assert lines[1].endswith(f"systemctl disable --now {name}")


def test_the_button_of_the_app_opens_the_web_ui() -> None:
    """TrueNAS makes it from the last part of docker-compose.yml, Unraid from a label of the image: both with the usual port."""
    compose, dockerfile = ((ROOT / name).read_text(encoding="utf-8") for name in ("docker-compose.yml", "Dockerfile"))
    portal = re.findall(r"^  [- ] (\w+): (.*?)(?: +#.*)?$", compose.split("\nx-portals:\n")[1], re.MULTILINE)
    assert portal == [("name", "Web UI"), ("scheme", "https"), ("host", "0.0.0.0"), ("port", f"{DEFAULT_PORT}"), ("path", "/")]
    assert f'"{DEFAULT_PORT}:{DEFAULT_PORT}"' in compose
    assert f'net.unraid.docker.webui="https://[IP]:[PORT:{DEFAULT_PORT}]/"' in dockerfile


def test_a_container_made_by_hand_is_told_all_it_needs() -> None:
    """Unraid reads no docker-compose.yml: the README names its port and its folders, and without /dev the log does."""
    compose, readme = ((ROOT / name).read_text(encoding="utf-8") for name in ("docker-compose.yml", "README.md"))
    volumes = re.findall(r"^      - (\S+) +#", compose.split("\n    volumes:\n")[1].split("\n    tmpfs:")[0], re.MULTILINE)
    assert volumes == ["./config:/config", "/lib/modules:/lib/modules:ro", "/dev:/dev:ro"]
    (row,) = (line for line in readme.splitlines() if line.startswith("| Unraid |"))
    assert all(f"`{volume.split(':')[1]}`" in row for volume in volumes) and f"port {DEFAULT_PORT}" in row
    assert volumes[-1] in MESSAGES["no_drives"]
