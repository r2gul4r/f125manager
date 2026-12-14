"""Recognise the player's pre-start strategy editor while F1 is sending menu events only."""

import os
import re
import subprocess
from time import monotonic
from typing import NamedTuple

import numpy as np

from game_mfd import GameWindow
from practice_programmes import ocr_pages


def menu_settings(rows, image):
    words = [re.sub(r"\s+", "", r["text"]).casefold() for r in rows]
    text = " ".join(words)
    if not any(w in text for w in ("연료량", "fuelload", "fuelamount", "startingfuel")):
        return None
    if not any(w in text for w in ("전략예상", "전략예측", "strategy", "레이스전략")):
        return None
    # Read the race distance in the middle of the Stops / Laps / Time summary.
    # Some OCR languages omit the one-character Korean Laps heading.
    counts = set()
    for left, label in zip(rows, words):
        if label not in ("피트스톱", "피트스탑", "pitstops", "stops"):
            continue
        h = left["h"]
        right = next(
            (
                r
                for r, w in zip(rows, words)
                if w in ("시간", "time")
                and r["x"] > left["right"]
                and abs(r["y"] - left["y"]) < h
            ),
            None,
        )
        if right:
            for r, w in zip(rows, words):
                if (
                    left["right"] < r["x"] < right["x"]
                    and 0 < r["y"] - left["y"] < 3 * h
                    and re.fullmatch(r"\d{1,3}", w)
                    and 2 <= int(w) <= 100
                ):
                    counts.add(int(w))
    if len(counts) != 1:
        return None
    # Identify the starting surface independently of the game's pace or fuel estimate.
    tops = [
        r for r, w in zip(rows, words) if w in ("타이어수명", "tyrelife", "tirelife")
    ]
    bottoms = [r for r, w in zip(rows, words) if w in ("피트랩", "pitlap", "pitlaps")]
    surfaces = set()
    for top in tops:
        bottom = next(
            (
                r
                for r in sorted(bottoms, key=lambda r: r["y"])
                if r["y"] > top["y"] and abs(r["x"] - top["x"]) < top["h"] * 4
            ),
            None,
        )
        if not bottom:
            continue
        x, y = int(top["x"]), int(top["y"] + top["h"])
        rgb = np.asarray(
            image.crop(
                (
                    x,
                    y,
                    min(image.width, x + max(12, round(image.width * 0.035))),
                    int(bottom["y"]),
                )
            ).convert("RGB"),
            dtype=np.int16,
        )
        if not rgb.size:
            continue
        r, g, b = rgb.transpose(2, 0, 1)
        wet = (b > 125) & (b > r + 45) & (b > g + 25)
        inter = (g > 120) & (g > r + 40) & (g > b + 35)
        surfaces.add(5 if wet.mean() > 0.008 else 3 if inter.mean() > 0.008 else 0)
    if len(surfaces) != 1:
        return None
    return (
        counts.pop(),
        surfaces.pop(),
        "sprint" if "스프린트" in text or "sprint" in text else None,
    )


class MenuEvidence(NamedTuple):
    laps: int
    weather: int
    kind: str | None
    offers: tuple
    required: tuple
    ambiguous: bool = False


def _compact(text):
    return re.sub(r"\s+", "", text).casefold()


def _requirements(rows):
    names = {
        "s": "S",
        "m": "M",
        "h": "H",
        "soft": "S",
        "소프트": "S",
        "medium": "M",
        "미디엄": "M",
        "미디움": "M",
        "hard": "H",
        "하드": "H",
        "intermediate": "I",
        "인터미디엇": "I",
        "wet": "W",
        "웨트": "W",
    }
    clauses = []
    for row in rows:
        text = _compact(row["text"])
        match = re.match(
            r"^(?:(?:mandatory|required)(?:dry-weather|dryweather)?(?:race)?(?:tyres?|tires?|compounds?)|필수(?:사용)?(?:타이어|컴파운드))[:：]?(.*)$",
            text,
        )
        if not match:
            if (
                "mandatory" in text
                or "requiredcompound" in text
                or "mustuse" in text
                or ("필수" in text and ("타이어" in text or "컴파운드" in text))
            ):
                return None
            continue
        value = match[1]
        if not value:
            neighbours = sorted(
                (
                    r
                    for r in rows
                    if r["x"] >= row["right"]
                    and abs(r["y"] - row["y"]) < row["h"] * 0.6
                ),
                key=lambda r: r["x"],
            )
            value = "".join(_compact(r["text"]) for r in neighbours)
        # The F1 editor requires at least one of the nominated race compounds.
        both = value.startswith("both") or value.endswith(("모두", "둘다"))
        value = (
            value.removeprefix("both")
            .removeprefix("oneof")
            .removesuffix("모두")
            .removesuffix("둘다")
            .removesuffix("중하나")
        )
        parts = re.split(r"(?:또는|혹은|그리고|및|and|or|[,/·])", value)
        if not all(t in names for t in parts):
            return None
        if both:
            clauses.extend((names[t],) for t in parts)
        else:
            clauses.append(tuple(sorted({names[t] for t in parts})))
    return tuple(sorted(set(clauses)))


def _graph_tyre(rgb, x, y, width, height):
    # Sample the shaded body at three positions clear of the stint-length text.
    readings = []
    for fraction in (0.28, 0.48, 0.72):
        col = round(x + fraction * width)
        patch = rgb[round(y + 0.80 * height) : round(y + 0.88 * height), col : col + 2]
        if not patch.size:
            return None
        r, g, b = np.median(patch, axis=(0, 1))
        if r > 33 and g > 30 and min(r, g) > b + 22 and r >= g - 4:
            tyre = "M"
        elif r > max(g, b) + 25:
            tyre = "S"
        elif g > max(r, b) + 20:
            tyre = "I"
        elif b > max(r, g) + 20:
            tyre = "W"
        elif min(r, g, b) >= 38 and max(r, g, b) - min(r, g, b) < 12:
            tyre = "H"
        else:
            return None
        # The coloured slope must be visible too. A dark neutral background alone
        # would otherwise look like a hard tyre on an empty or disabled card.
        trace = rgb[round(y) : round(y + 0.80 * height), col : col + 2].astype(np.int16)
        if not trace.size:
            return None
        red, green, blue = trace.transpose(2, 0, 1)
        bright = {
            "M": (red > 145) & (green > 120) & (blue + 55 < green),
            "S": (red > 145) & (red > green + 55) & (red > blue + 40),
            "I": (green > 125) & (green > red + 40) & (green > blue + 25),
            "W": (blue > 125) & (blue > red + 45) & (blue > green + 20),
            "H": (trace.min(axis=2) > 150) & (np.ptp(trace, axis=2) < 35),
        }
        if not bright[tyre].any():
            return None
        readings.append(tyre)
    return readings[0] if len(set(readings)) == 1 else None


def _card_offer(rows, rgb, top, laps):
    h, x, y = top["h"], top["x"], top["y"]
    left = [r for r in rows if r["right"] < x and abs(r["y"] - y) < 2 * h]
    if not any(
        re.search(
            r"(?:기본|대안|대체|추천|기본값)전략|(?:default|alternative|primary|suggested|recommended)strategy",
            _compact(r["text"]),
        )
        for r in left
    ):
        return None
    bottom = next(
        (
            r
            for r in sorted(rows, key=lambda r: r["y"])
            if r["y"] > y
            and abs(r["x"] - x) < 3 * h
            and _compact(r["text"]) in ("피트랩", "pitlap", "pitlaps")
        ),
        None,
    )
    if not bottom:
        return None
    base = bottom["y"]
    stop_labels = [
        r
        for r in rows
        if r["x"] < x
        and y < r["y"] < base
        and _compact(r["text"]) in ("피트스톱", "피트스탑", "pitstops", "stops")
    ]
    if len(stop_labels) != 1:
        return None
    label = stop_labels[0]
    stops = {
        int(r["text"])
        for r in rows
        if r["text"].isascii()
        and r["text"].isdigit()
        and abs(r["x"] - label["x"]) < h
        and 0 < r["y"] - label["y"] < 3 * h
    }
    if len(stops) != 1:
        return None
    stop_count = stops.pop()
    # Locate the plot bottom and end tick independently from the stint labels.
    zero = [
        r
        for r in rows
        if _compact(r["text"]) == "0%"
        and x - 5 * h < r["x"] < x
        and abs(r["y"] - base) < 2 * h
    ]
    ends = [
        r
        for r in rows
        if r["text"].strip() == str(laps) and r["x"] > x and abs(r["y"] - base) < h
    ]
    if len(ends) != 1 or len(zero) != 1:
        return None
    end_x = (ends[0]["x"] + ends[0]["right"]) / 2
    plot_top = top["y"] + top["h"] * 1.7
    plot_bottom = zero[0]["y"] + zero[0]["h"] / 2
    digits = [
        r
        for r in rows
        if x < r["x"] < end_x
        and r["text"].isascii()
        and r["text"].isdigit()
        and plot_bottom - 2.7 * h < r["y"] < plot_bottom - 0.75 * h
    ]
    digits.sort(key=lambda r: r["x"])
    if (
        len(digits) != stop_count + 1
        or sum(int(r["text"]) for r in digits) != laps
        or end_x <= x
    ):
        return None
    at, offer = 0, []
    unit = (end_x - x) / laps
    for r in digits:
        length = int(r["text"])
        if not length or abs(
            (r["x"] + r["right"]) / 2 - (x + (at + length / 2) * unit)
        ) > max(h * 0.6, unit * 0.38):
            return None
        tyre = _graph_tyre(
            rgb, x + at * unit, plot_top, length * unit, plot_bottom - plot_top
        )
        if tyre is None:
            return None
        offer.append((tyre, length))
        at += length
    return tuple(offer)


def menu_evidence(rows, image):
    settings = menu_settings(rows, image)
    if not settings:
        return None
    required = _requirements(rows)
    blocked = any(
        re.search(
            r"invalidstrategy|strategyinvalid|strategyunavailable|unavailablestrategy|cannotselect|notavailable|선택할수없|유효하지않|사용불가|선택불가",
            _compact(r["text"]),
        )
        for r in rows
    )
    rgb = np.asarray(image.convert("RGB"))
    offers = []
    if required is not None and not blocked:
        for top in rows:
            if _compact(top["text"]) in ("타이어수명", "tyrelife", "tirelife"):
                offer = _card_offer(rows, rgb, top, settings[0])
                if (
                    offer
                    and offer not in offers
                    and all(
                        set(group).intersection(t for t, _ in offer)
                        for group in required
                    )
                ):
                    offers.append(offer)
    return MenuEvidence(*settings, tuple(offers), required or (), required is None or blocked)


def read_grid_menu():
    if os.name != "nt":
        return None
    try:
        game = GameWindow()
        image = game.capture()
        pages = ocr_pages(image)
        game.check()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    readings = {value for p in pages if (value := menu_evidence(p["rows"], image))}
    return readings.pop() if len(readings) == 1 else None


class GridMenu:
    def __init__(self):
        self.key = None
        self.next_scan = 0
        self.settings = None

    def read(self, key):
        if key != self.key or monotonic() >= self.next_scan:
            self.settings = read_grid_menu()
            self.key = key
            self.next_scan = monotonic() + 2
        return self.settings
