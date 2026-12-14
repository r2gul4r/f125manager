"""Recognise the foreground practice menu and attach observations to one driven run."""

import json
import logging
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time_ns

from game_mfd import GameWindow

LOG = logging.getLogger(__name__)
PROGRAMMES = {
    "race": ("race strategy", "race pace", "레이스 전략", "레이스 시뮬레이션"),
    "qualifying": (
        "qualifying pace",
        "qualifying simulation",
        "예선 페이스",
        "퀄리파잉 페이스",
        "퀄리파잉 시뮬레이션",
    ),
    "tyre": ("tyre management", "tire management", "타이어 관리"),
    "fuel": ("fuel management", "연료 관리"),
    "track": ("track acclimatisation", "track acclimatization", "트랙 적응"),
    "ers": ("ers management", "ers 관리"),
}
FUEL = (
    "average fuel burn",
    "average fueI burn",
    "average fuel consumption",
    "average fuel usage",
    "평균 연료 소모량",
    "평균 열료 소모량",
    "평균 연료 소비량",
    "평균 연료 사용량",
)
WEAR = (
    "tyre wear factor",
    "tire wear factor",
    "타이어 마모 계수",
    "타이어 마모 인수",
    "타이어 마모 배율",
)
MENU = ("programme", "program", "프로그램", "drive out", "트랙으로", "시뮬레이션")
RESULT = ("results", "completed", "perfected", "결과", "완료", "달성")
NUMBER = r"(\d{1,3}(?:[.,]\d{1,4})?)"
FUEL_VALUE = re.compile(
    NUMBER + r"\s*(kg(?:\s*/\s*(?:lap|랩))?|킬로그램)(?:\s*per\s*lap)?", re.IGNORECASE
)
WEAR_VALUE = re.compile(r"(?:[x×]\s*)?" + NUMBER + r"\s*([x×배%]?)", re.IGNORECASE)


def compact(text):
    return re.sub(r"\s+", "", text).casefold()


def has(text, terms):
    return any(compact(term) in compact(text) for term in terms)


def read_metric(rows, labels, pattern):
    """Accept a unique value on the label's row or immediately below its column."""
    found = []
    for row in rows:
        label = next((s for s in labels if compact(s) in compact(row["text"])), None)
        if not label:
            continue
        marker = re.search(
            r"\s*".join(map(re.escape, compact(label))), row["text"], re.IGNORECASE
        )
        suffix = row["text"][marker.end() :].strip(":· ") if marker else ""
        candidates = [suffix] if suffix else []
        if not suffix:
            for cell in rows:
                dy = cell["y"] - row["y"]
                h = max(row["h"], cell["h"], 1)
                inline = abs(dy) < h * 0.65 and cell["x"] >= row["right"] - h
                below = (
                    h * 0.65 <= dy <= 2.8 * h
                    and row["x"] - h <= cell["x"] <= row["right"] + h
                )
                if inline or below:
                    candidates.append(cell["text"].strip())
        for text in candidates:
            match = pattern.fullmatch(text)
            if match:
                number = float(match[1].replace(",", "."))
                if pattern is WEAR_VALUE and match[2] == "%":
                    number /= 100
                if 0 < number <= (15 if pattern is FUEL_VALUE else 5):
                    found.append((text, number))
    return found[0] if len(set(found)) == 1 else None


def read_page(rows):
    text = "\n".join(r["text"] for r in rows)
    kinds = [kind for kind, names in PROGRAMMES.items() if has(text, names)]
    # In a multi-tile menu, only the named detail heading identifies selection.
    if len(kinds) > 1:
        selected = [
            kind
            for kind in kinds
            if any(
                row.get("highlighted") and has(row["text"], PROGRAMMES[kind])
                for row in rows
            )
        ]
        kinds = [
            kind
            for kind in kinds
            if any(
                has(row["text"], PROGRAMMES[kind])
                and has(row["text"], ("overview", "개요", *RESULT))
                for row in rows
            )
        ] or selected
    kind = kinds[0] if len(kinds) == 1 else None
    fuel, wear = (
        read_metric(rows, FUEL, FUEL_VALUE),
        read_metric(rows, WEAR, WEAR_VALUE),
    )
    if kind and has(
        text,
        ("programme failed", "programme aborted", "프로그램 실패", "프로그램 중단"),
    ):
        return "aborted", kind, None, None
    if (
        has(text, FUEL)
        or has(text, WEAR)
        or (
            kind
            and any(
                has(r["text"], PROGRAMMES[kind]) and has(r["text"], RESULT)
                for r in rows
            )
        )
    ):
        return "result", kind, fuel, wear
    if kind and (
        has(text, MENU)
        or any(
            compact(row["text"]) in {compact(name) for name in PROGRAMMES[kind]}
            for row in rows
        )
    ):
        return "selection", kind, None, None
    return "unknown", None, None, None


def ocr_pages(image):
    """Return positioned OCR lines for a game image using installed Windows languages."""
    image.thumbnail((2200, 1600))
    with TemporaryDirectory(prefix="f125-practice-") as directory:
        path = Path(directory) / "practice.png"
        image.save(path)
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(Path(__file__).with_name("practice_ocr.ps1")),
                str(path),
            ],
            capture_output=True,
            check=False,
            timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace")[-500:])
    return json.loads(result.stdout.decode("utf-8-sig"))


def recognise(image):
    pages = ocr_pages(image)
    grey = image.convert("L")
    for page in pages:
        for row in page["rows"]:
            x, y, right, h = (int(row[k]) for k in ("x", "y", "right", "h"))
            if right > x and h > 0:
                hist = grey.crop((x, y, right, y + h)).histogram()
                row["highlighted"] = sum(hist[195:]) > 0.60 * sum(hist) and sum(
                    hist[:90]
                ) > 0.04 * sum(hist)
    readings = [read_page(page["rows"]) for page in pages]
    # Only compare languages that actually recognised the screen. Conflicts are ambiguous.
    useful = [r for r in readings if r[0] != "unknown"]
    complete = [r for r in useful if r[0] == "result" and r[2] and r[3]]
    choices = complete or useful
    return (
        choices[0]
        if choices and all(r == choices[0] for r in choices)
        else ("unknown", None, None, None)
    )


def mode_id(raw):
    if identity := raw.get("sessionIdentity"):
        return identity[0]
    rules = raw.get("strategyRules") or ()
    return rules[1] if len(rules) > 1 else None


def season_key(raw):
    mode = mode_id(raw)
    if mode not in (27, 79):
        return None
    season = (raw.get("sessionIdentity") or (None, raw.get("seasonLink")))[1]
    return f"{raw['format']}/{mode}/{season}" if season else None


def weekend_key(raw):
    if not raw.get("seasonLink") or not raw.get("weekendLink") or mode_id(raw) is None:
        return None
    return f"{raw['format']}/{mode_id(raw)}/{raw['seasonLink']}/{raw['weekendLink']}/{raw['track']}"


class ProgrammeStore:
    def __init__(self, path):
        self.path = path
        self.revision = 0
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS career_seasons(season TEXT PRIMARY KEY, save TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS career_sessions(
                    season TEXT, uid TEXT, gp TEXT, track INTEGER, PRIMARY KEY(season,uid));
                CREATE TABLE IF NOT EXISTS programme_runs(
                    weekend TEXT, uid TEXT, epoch INTEGER, start INTEGER, end_ms INTEGER,
                    data TEXT NOT NULL, PRIMARY KEY(weekend,uid,epoch,start));
                CREATE INDEX IF NOT EXISTS programme_weekend ON programme_runs(weekend,end_ms);
            """)

    def careers(self, season):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT save FROM career_seasons WHERE season=?", (season,)
            ).fetchone()
            names = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT save FROM career_seasons ORDER BY save"
                )
            ]
        return {"season": season, "save": row[0] if row else None, "saves": names}

    def save_names(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("SELECT season,save FROM career_seasons"))

    def bind(self, season, save):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO career_seasons VALUES(?,?) ON CONFLICT(season) DO UPDATE SET save=excluded.save",
                (season, save),
            )

    def record(self, weekend, uid, epoch, start, data):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO programme_runs VALUES(?,?,?,?,?,?)",
                (
                    weekend,
                    str(uid),
                    epoch,
                    start,
                    time_ns() // 1_000_000,
                    json.dumps(data),
                ),
            )
        self.revision += 1

    def results(self, weekend, cutoff):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                json.loads(r[0])
                for r in db.execute(
                    """SELECT data FROM programme_runs WHERE weekend=? AND end_ms<=?
                   AND COALESCE(json_extract(data,'$.invalidatedMs'),?)>=? ORDER BY end_ms DESC, rowid DESC""",
                    (weekend, cutoff, cutoff, cutoff),
                )
            ]

    def manual_results(self, weekend, cutoff):
        return [r for r in self.results(weekend, cutoff) if r.get("source") == "ddu"]

    def indexed_race_weekend(self, uid, laps):
        """Recover FP evidence only for an already identified race session."""
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT DISTINCT c.season, c.gp, c.track FROM career_sessions c
                JOIN sessions s ON s.uid=c.uid AND s.gp=c.gp
                WHERE c.uid=? AND c.gp LIKE 'live/%' AND json_extract(s.summary,'$.totalLaps')=?
                AND json_extract(s.summary,'$.sessionName') IN ('Race','Race 2','Race 3','Sprint')
            """, (str(uid), laps)).fetchall()
        if len(rows) == 1:
            season, gp, track = rows[0]
            parts = gp.split("/")
            if len(parts) == 5 and parts[3] == season.split("/")[-1] and parts[4].isdecimal():
                return f"{season}/{parts[4]}/{track}"
        return None

    def rewind(self, weekend, uid, target):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """UPDATE programme_runs SET data=json_set(data,'$.invalidatedMs',?)
                       WHERE weekend=? AND uid=? AND json_extract(data,'$.endFrame')>?
                       AND json_extract(data,'$.invalidatedMs') IS NULL""",
                (time_ns() // 1_000_000, weekend, str(uid), target),
            )
        self.revision += 1

    def index_session(self, db, raw, gp):
        season = season_key(raw)
        if season:
            db.execute(
                "INSERT OR IGNORE INTO career_sessions VALUES(?,?,?,?)",
                (season, str(raw["uid"]), gp, raw["track"]),
            )

    def archive(self, season):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                """
                SELECT c.season,c.uid,c.track,s.summary FROM career_sessions c
                JOIN sessions s ON s.gp=c.gp AND s.uid=c.uid
                LEFT JOIN career_seasons a ON a.season=c.season
                WHERE c.season=? OR a.save=(SELECT save FROM career_seasons WHERE season=?)
                ORDER BY s.rowid DESC""",
                (season, season),
            )
            return [
                dict(season=key, uid=uid, track=track, **json.loads(summary))
                for key, uid, track, summary in rows
            ]

    def previous_reasons(self, raw):
        # Pass only decision categories. Never send an old race's tyre choice,
        # stint length, pace or position to the race solver.
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                """
                SELECT DISTINCT json_extract(plan,'$.strategyEvidence.changeReason')
                FROM plan_decisions WHERE gp LIKE ? AND uid<>? AND superseded IS NULL AND json_valid(plan)
            """,
                (f"live/{raw['format']}/{raw['track']}/%", str(raw["uid"])),
            )
            return [reason for (reason,) in rows if reason]


class PracticeMonitor:
    def __init__(self, store):
        self.store = store
        self.session = self.selected = self.run = self.pending = None
        self.provisional = None
        self.needs_title = False
        self.status = "waiting"

    def observe(self, raw, screen):
        if identity := raw.get("sessionIdentity"):
            raw = {
                **raw,
                **dict(
                    zip(
                        (
                            "gameMode",
                            "seasonLink",
                            "weekendLink",
                            "track",
                            "sessionType",
                        ),
                        identity,
                        strict=True,
                    )
                ),
            }
        weekend = weekend_key(raw) if raw.get("sessionType") in (1, 2, 3, 4) else None
        session = (weekend, raw.get("uid"), raw.get("epoch", 0))
        if session != self.session or raw.get("spectating") or raw.get("handoff"):
            if (
                weekend
                and self.session
                and self.session[:2] == session[:2]
                and raw.get("rewindLimits")
            ):
                self.store.rewind(weekend, raw["uid"], raw["rewindLimits"][-1][1])
            self.selected = self.run = self.pending = None
            self.needs_title = False
            if weekend and self.provisional and self.provisional[1] > monotonic():
                self.selected = self.provisional[0]
                self.needs_title = True
            self.provisional = None
            self.session = session
        car = next(
            (c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None
        )
        if (
            not raw.get("sessionType")
            and not raw.get("spectating")
            and not raw.get("handoff")
        ):
            page, kind, _, _ = screen()
            if page == "selection":
                self.provisional = kind, monotonic() + 60
            return
        if not weekend or raw.get("spectating") or raw.get("handoff"):
            self.status = "waiting"
            return
        driving = car and (raw.get("ageMs") or 0) < 2000 and (
            car.get("driverStatus") in (1, 2, 3)
            or car.get("driverStatus") == 4
            and car.get("speed", 0) > 0
        ) and not car.get("pit")
        if driving:
            self.pending = None
            if self.selected and not self.run:
                self.run = {
                    "programme": self.selected,
                    "firstLap": car["lap"],
                    "start": raw.get("timingFrame", car["lap"]),
                    "compound": car.get("compound"),
                    "weather": raw.get("weather"),
                    "session": str(raw["uid"]),
                }
            if self.run:
                self.run["lastLap"] = car["lap"]
                self.run["endFrame"] = raw.get("timingFrame")
                if car.get("compound") != self.run["compound"]:
                    self.run["compound"] = None
                if raw.get("weather") != self.run["weather"]:
                    self.run["weather"] = None
                self.status = "driving"
            return
        page, kind, fuel, wear = screen()
        if page == "unknown":
            self.pending = None
            return
        if page == "selection":
            self.selected, self.run, self.pending = kind, None, None
            self.needs_title = False
            self.status = "selected"
            return
        if page == "aborted" or (self.run and kind and kind != self.run["programme"]):
            self.selected = self.run = self.pending = None
            return
        if not self.run:
            self.pending = None
            return
        if self.needs_title and not kind:
            self.pending = None
            return
        if self.run["programme"] == "race":
            if not (fuel and wear):
                self.pending = None
                return
        elif not kind:
            return
        reading = (kind, fuel, wear)
        if self.pending != reading:
            self.pending = reading
            return
        data = dict(self.run, endFrame=raw.get("timingFrame", self.run.get("endFrame")), epoch=session[2])
        if fuel and wear and self.run["programme"] == "race":
            data.update(
                fuelText=fuel[0], kgPerLap=fuel[1], wearText=wear[0], wearFactor=wear[1]
            )
        self.store.record(*session, data["start"], data)
        self.selected = self.run = self.pending = None
        self.status = "recorded"

    def watch(self, receiver, stop):
        while not stop.is_set():
            try:
                raw = receiver.snapshot() if receiver else {}
                if receiver and os.name == "nt":
                    if (raw.get("ageMs") or 0) > 120000:
                        raw = {}

                    def screen(raw=raw):
                        try:
                            image = GameWindow().capture()
                        except ValueError:
                            return ("unknown", None, None, None)
                        page = recognise(image)
                        latest = receiver.snapshot()
                        if raw.get("uid") and (
                            latest.get("uid"),
                            latest.get("epoch"),
                        ) != (raw.get("uid"), raw.get("epoch")):
                            return ("unknown", None, None, None)
                        return page

                    self.observe(raw, screen)
            except (
                OSError,
                ValueError,
                sqlite3.Error,
                subprocess.TimeoutExpired,
            ) as exc:
                if self.status != str(exc):
                    LOG.warning("Practice screen: %s", exc)
                self.status = str(exc)
            stop.wait(0.6)
