"""The drawing of a hard drive (hddArt in drives.js): its arm stays inside the case, and its head over the platter."""

from __future__ import annotations

import math
import re
from pathlib import Path

STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
NUMBER = r"(-?\d+(?:\.\d+)?)"
# A path of the arm: a start and straight lines, each relative to the point before it.
ARM_PATH = re.compile(rf"M{NUMBER} {NUMBER}l((?:[ -]?\d+(?:\.\d+)?)+)z")


def drawing() -> str:
    """The source of hddArt."""
    script = (STATIC / "drives.js").read_text(encoding="utf-8")
    return script[script.index("function hddArt()") : script.index("function chip(")]


def circle(source: str, name: str) -> tuple[float, float, float]:
    """Centre and radius of the circle of this class."""
    match = re.search(rf'class: "{name}", cx: {NUMBER}, cy: {NUMBER}, r: {NUMBER} ', source)
    assert match is not None, name
    return float(match.group(1)), float(match.group(2)), float(match.group(3))


def arm_points(source: str) -> dict[str, list[tuple[float, float]]]:
    """The corners of each path that turns with the arm, by class."""
    arm = source[source.index("arm.append(") :]
    paths: dict[str, list[tuple[float, float]]] = {}
    for name, d in re.findall(r'svg\("path", \{ class: "([a-z-]+)", d: "([^"]+)" \}\)', arm):
        match = ARM_PATH.fullmatch(d)
        assert match is not None, f"{name}: only 'M x y l dx dy ... z' is understood here, not {d}"
        steps = [float(number) for number in re.findall(NUMBER, match.group(3))]
        assert len(steps) % 2 == 0, name
        points = [(float(match.group(1)), float(match.group(2)))]
        for dx, dy in zip(steps[::2], steps[1::2], strict=True):
            points.append((points[-1][0] + dx, points[-1][1] + dy))
        paths[name] = points
    return paths


def angles() -> tuple[float, list[float]]:
    """The angle of the parked arm, and those the seek animation turns it to (style.css)."""
    style = (STATIC / "style.css").read_text(encoding="utf-8")
    parked = re.search(r"\.drive-art\.parked \.arm \{\s*transform: rotate\((-?\d+)deg\);", style)
    seek = re.search(r"@keyframes seek \{(.*?)\n\}", style, re.DOTALL)
    assert parked is not None and seek is not None
    return float(parked.group(1)), [float(angle) for angle in re.findall(r"rotate\((-?\d+)deg\)", seek.group(1))]


def turned(point: tuple[float, float], centre: tuple[float, float], angle: float) -> tuple[float, float]:
    """A point turned about the centre by this many degrees, clockwise on the screen as CSS rotate() does."""
    x, y = point[0] - centre[0], point[1] - centre[1]
    cos, sin = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return centre[0] + x * cos - y * sin, centre[1] + x * sin + y * cos


def test_the_arm_stays_inside_the_case() -> None:
    """No part of the arm crosses the outline of the case, at any angle between parked and the innermost track.

    The voice coil behind the bearing used to reach past the right edge
    while the arm moved. The outlines are counted: half a stroke each side.
    """
    source = drawing()
    style = (STATIC / "style.css").read_text(encoding="utf-8")
    case = re.search(rf'class: "case", x: {NUMBER}, y: {NUMBER}, width: {NUMBER}, height: {NUMBER},', source)
    stroke = re.search(rf"\.drive-art\.hdd \{{\s*stroke-width: {NUMBER};", style)
    origin = re.search(rf"\.drive-art \.arm \{{\s*transform-origin: {NUMBER}px {NUMBER}px;", style)
    assert case is not None and stroke is not None and origin is not None
    left, top, width, height = (float(number) for number in case.groups())
    half = float(stroke.group(1)) / 2
    bearing = circle(source, "bearing")
    # The arm turns about its bearing.
    assert (float(origin.group(1)), float(origin.group(2))) == bearing[:2]
    paths = arm_points(source)
    assert {"coil", "coil-gap", "arm-body", "arm-hole"} <= set(paths)
    parked, seek = angles()
    low, high = min(parked, *seek), max(parked, *seek)
    for tenth in range(round(low * 10), round(high * 10) + 1):
        for name, points in paths.items():
            for point in points:
                x, y = turned(point, bearing[:2], tenth / 10)
                inside = left + 2 * half <= x <= left + width - 2 * half and top + 2 * half <= y <= top + height - 2 * half
                assert inside, f"{name} reaches ({x:.2f}, {y:.2f}) at {tenth / 10}°, over the outline of the case"


def test_the_head_stays_over_the_platter() -> None:
    """While the drive reads or writes, the head moves between the hub and the edge of the platter; parked, it is off it."""
    source = drawing()
    slider = re.search(rf'class: "slider", .*?transform: "rotate\({NUMBER} {NUMBER} {NUMBER}\)"', source)
    assert slider is not None
    head = float(slider.group(2)), float(slider.group(3))
    bearing, disc, hub = circle(source, "bearing"), circle(source, "disc"), circle(source, "hub")
    assert disc[:2] == hub[:2]
    parked, seek = angles()
    for tenth in range(round(min(seek) * 10), round(max(seek) * 10) + 1):
        x, y = turned(head, bearing[:2], tenth / 10)
        assert hub[2] + 1 < math.hypot(x - disc[0], y - disc[1]) < disc[2] - 1, f"the head leaves the tracks at {tenth / 10}°"
    x, y = turned(head, bearing[:2], parked)
    assert math.hypot(x - disc[0], y - disc[1]) > disc[2] + 1
