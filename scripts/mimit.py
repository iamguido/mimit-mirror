#!/usr/bin/env python3
"""Mirror MIMIT and materialize an analytical SQLite database. Python 3.11+."""
import argparse
import csv
import hashlib
import http.client
import io
import json
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

NAMES = ("prezzo_alle_8.csv", "anagrafica_impianti_attivi.csv")
HEADERS = (
    ("idImpianto", "descCarburante", "prezzo", "isSelf", "dtComu"),
    ("idImpianto", "Gestore", "Bandiera", "Tipo Impianto", "Nome Impianto",
     "Indirizzo", "Comune", "Provincia", "Latitudine", "Longitudine"),
)
MIN_ROWS = (40000, 10000)
BASE_URL = "https://www.mimit.gov.it/images/exportCSV/"
ROOT = Path(__file__).resolve().parents[1]
ROME = ZoneInfo("Europe/Rome")

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def today():
    return datetime.now(ROME).date()

def decode(raw):
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError("CSV encoding invalid")

def read_csv(raw, index, min_rows=None):
    f = io.StringIO(decode(raw), newline="")
    line = f.readline().strip()
    match = re.fullmatch(r"Estrazione\s+del\s+(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})(?:\s*[|;]+)?", line, re.I)
    if not match:
        raise ValueError(f"{NAMES[index]}: invalid extraction header {line[:100]!r}")
    value = match.group(1)
    day = date.fromisoformat(value) if "-" in value else datetime.strptime(value, "%d/%m/%Y").date()
    if day > today():
        raise ValueError(f"{NAMES[index]}: future extraction {day}")
    header_line = f.readline().strip()
    delimiter = None
    for candidate in ("|", ";"):
        header = tuple(s.strip().strip('"') for s in header_line.split(candidate))
        if tuple(s.casefold() for s in header) == tuple(s.casefold() for s in HEADERS[index]):
            delimiter = candidate
            break
    if delimiter is None:
        raise ValueError(f"{NAMES[index]}: unexpected fields {header_line[:200]!r}")
    # The Ministry changed the separator on 10 February 2026; retain source bytes.
    rows, issues = [], []
    for line_no, line in enumerate(f, 3):
        raw_line = line.rstrip("\r\n")
        if not raw_line.strip():
            continue
        parts = raw_line.split(delimiter)
        try:
            row = next(csv.reader([raw_line], delimiter=delimiter, strict=True))
        except csv.Error:
            row = parts
        if len(row) != len(header):
            row = parts
        if index == 1 and delimiter == "|" and len(row) > len(header) and "gestori.prezzibenzina.it" in raw_line:
            # The known vendor suffix occurs in names and sometimes in the operator field.
            # Protect only pipes immediately preceding that suffix, never guess other fields.
            token = "\ue000"
            if token not in raw_line:
                protected = re.sub(r"\|+\s*gestori\.prezzibenzina\.it",
                                   lambda x: x.group().replace("|", token), raw_line)
                repaired = [field.replace(token, "|") for field in protected.split("|")]
                if len(repaired) == len(header):
                    row = repaired
                    issues.append((line_no, "repaired", raw_line, "Unescaped pipe in vendor suffix"))
        if len(row) != len(header) or not row[0].strip().isdigit():
            issues.append((line_no, "rejected", raw_line, "Ambiguous or malformed record"))
            continue
        rows.append(row)
    rejected = sum(issue[1] == "rejected" for issue in issues)
    if len(rows) < (MIN_ROWS[index] if min_rows is None else min_rows):
        raise ValueError(f"{NAMES[index]}: suspiciously short file ({len(rows)} rows)")
    if rejected > max(10, len(rows) * .005):
        raise ValueError(f"{NAMES[index]}: too many malformed rows ({rejected})")
    return day.isoformat(), rows, issues

def validate(pair):
    results = [read_csv(raw, i) for i, raw in enumerate(pair)]
    if results[0][0] != results[1][0]:
        raise ValueError(f"CSV extraction dates differ: {results[0][0]} / {results[1][0]}")
    ids = {x[0] for x in results[1][1]}
    matched = sum(x[0] in ids for x in results[0][1])
    if matched < len(results[0][1]) * .9:
        raise ValueError("Less than 90% of price rows match the active station register")
    quality = {name: {kind: sum(y[1] == kind for y in x[2]) for kind in ("repaired", "rejected")}
               for name,x in zip(NAMES,results)}
    return results[0][0], [len(x[1]) for x in results], quality

def digest(raw):
    return hashlib.sha256(raw).hexdigest()

def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def archive(pair, observed_at, source):
    day, counts, quality = validate(pair)
    hashes = [digest(raw) for raw in pair]
    revision = digest("".join(hashes).encode())
    dest = ROOT / "history" / day[:4] / day[5:7] / day / revision
    meta = {"extraction_date": day, "revision": revision, "observed_at": observed_at,
            "source": source, "rows": dict(zip(NAMES, counts)), "quality": quality, "sha256": dict(zip(NAMES, hashes))}
    if (dest / "manifest.json").exists():
        old = json.loads((dest / "manifest.json").read_text())
        if old["sha256"] != meta["sha256"] or any(digest((dest / n).read_bytes()) != h for n,h in zip(NAMES,hashes)):
            raise ValueError(f"Archive integrity error: {dest}")
        if old.get("rows") != meta["rows"] or old.get("quality") != meta["quality"]:
            # Raw bytes and original observation time are immutable; parse diagnostics can improve.
            old.update({"rows": meta["rows"], "quality": meta["quality"], "quality_revalidated_at": now()})
            write_json(dest / "manifest.json", old)
        return old
    dest.mkdir(parents=True, exist_ok=True)
    for name, raw in zip(NAMES, pair):
        (dest / name).write_bytes(raw)
    write_json(dest / "manifest.json", meta)
    print(f"Archived {day}: {counts}; {revision[:12]}")
    return meta

def current():
    manifest = json.loads((ROOT / "latest/latest.json").read_text())
    pair = [(ROOT / "latest" / n).read_bytes() for n in NAMES]
    day, _, _ = validate(pair)
    if manifest["ultima_estrazione"] != day:
        raise ValueError("Current manifest and CSV dates disagree")
    return manifest, pair

def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], stderr=subprocess.PIPE)

def backfill():
    # A manifest commit is the publication boundary even when prior files were committed separately.
    commits = git("log", "--reverse", "--format=%H", "--", "latest/latest.json").decode().splitlines()
    for commit in commits:
        try:
            m = json.loads(git("show", f"{commit}:latest/latest.json"))
            pair = [git("show", f"{commit}:latest/{n}") for n in NAMES]
            day, _, _ = validate(pair)
            if m["ultima_estrazione"] != day:
                raise ValueError("manifest date differs")
            stamp = m.get("aggiornato_il") or git("show", "-s", "--format=%cI", commit).decode().strip()
            archive(pair, stamp, f"git:{commit}")
        except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as e:
            print(f"::warning::Historical commit {commit[:12]} skipped: {e}")

def download(name):
    req = urllib.request.Request(BASE_URL + name, headers={"User-Agent": "MIMIT-Mirror/1.0", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=60) as response:
        data = response.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024:
            raise ValueError(f"{name}: file exceeds safety limit")
        return data

def sync():
    try:
        old, pair = current()
        archive(pair, old.get("aggiornato_il", now()), "existing-mirror")
    except (OSError, ValueError, KeyError) as e:
        write_json(ROOT / "latest/status.json", {"checked_at": now(), "result": "existing_mirror_invalid", "error": str(e)})
        return 1
    status = {"checked_at": now(), "source": BASE_URL, "previous_extraction": old["ultima_estrazione"]}
    error = None
    for attempt in range(1, 4):
        try:
            new = [download(n) for n in NAMES]
            day, counts, quality = validate(new)
            meta = archive(new, now(), "official-mimit")
            status.update({"source_extraction": day, "rows": dict(zip(NAMES, counts)), "quality": quality,
                           "age_days": (today() - date.fromisoformat(day)).days, "attempts": attempt})
            if day < old["ultima_estrazione"]:
                status["result"] = "source_older_than_mirror"
            elif day == old["ultima_estrazione"] and new == pair:
                status["result"] = "unchanged"
                if old.get("righe") != meta["rows"] or old.get("quality") != meta["quality"]:
                    old.update({"righe": meta["rows"], "quality": meta["quality"]})
                    write_json(ROOT / "latest/latest.json", old)
            else:
                for n, raw in zip(NAMES, new):
                    (ROOT / "latest" / n).write_bytes(raw)
                write_json(ROOT / "latest/latest.json", {
                    "ultima_estrazione": day, "aggiornato_il": now(),
                    "files": {"prezzo_alle_8": "latest/" + NAMES[0],
                              "anagrafica_impianti_attivi": "latest/" + NAMES[1]},
                    "sha256": meta["sha256"], "righe": meta["rows"], "quality": meta["quality"], "revision": meta["revision"]})
                status["result"] = "updated"
            status["mirror_extraction"] = max(day, old["ultima_estrazione"])
            if status["age_days"] > 0:
                print(f"::warning::MIMIT extraction {day} is {status['age_days']} day(s) old")
            write_json(ROOT / "latest/status.json", status)
            return 0
        except (OSError, ValueError, UnicodeError, csv.Error, http.client.HTTPException) as e:
            error = str(e)
            print(f"Attempt {attempt}/3 failed: {error}", file=sys.stderr)
            if attempt < 3:
                time.sleep(20 * attempt)
    status.update({"result": "download_or_validation_failed", "error": error, "attempts": 3,
                   "mirror_extraction": old["ultima_estrazione"]})
    write_json(ROOT / "latest/status.json", status)
    return 1

SCHEMA = """
CREATE TABLE snapshots (
 revision TEXT PRIMARY KEY, extraction_date TEXT NOT NULL, observed_at TEXT NOT NULL,
 source TEXT NOT NULL, price_rows INTEGER NOT NULL, station_rows INTEGER NOT NULL);
CREATE TABLE stations (
 revision TEXT NOT NULL, row_number INTEGER NOT NULL, id_impianto INTEGER NOT NULL,
 gestore TEXT, bandiera TEXT, tipo_impianto TEXT, nome_impianto TEXT, indirizzo TEXT,
 comune TEXT, provincia TEXT, latitudine TEXT, longitudine TEXT,
 PRIMARY KEY (revision,row_number), FOREIGN KEY(revision) REFERENCES snapshots(revision));
CREATE TABLE prices (
 revision TEXT NOT NULL, row_number INTEGER NOT NULL, id_impianto INTEGER NOT NULL,
 carburante TEXT, prezzo_originale TEXT, prezzo_millesimi INTEGER,
 is_self INTEGER, comunicazione_originale TEXT, comunicazione_iso TEXT,
 PRIMARY KEY(revision,row_number), FOREIGN KEY(revision) REFERENCES snapshots(revision));
CREATE TABLE import_issues (revision TEXT NOT NULL, file_name TEXT NOT NULL, line_number INTEGER, severity TEXT, raw_line TEXT, reason TEXT);
CREATE INDEX idx_station_join ON stations(revision,id_impianto);
CREATE INDEX idx_station_geo ON stations(provincia,comune,bandiera,revision);
CREATE INDEX idx_price_join ON prices(revision,id_impianto,carburante,is_self);
CREATE INDEX idx_snapshot_date ON snapshots(extraction_date,observed_at);
CREATE VIEW daily_revisions AS
 SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY extraction_date
 ORDER BY julianday(observed_at) DESC, revision DESC) AS choice FROM snapshots) WHERE choice=1;
CREATE VIEW daily_prices AS
 SELECT d.extraction_date, p.*, s.bandiera, s.comune, s.provincia, s.indirizzo,
 s.nome_impianto, s.gestore, s.tipo_impianto, s.latitudine, s.longitudine
 FROM daily_revisions d JOIN prices p ON p.revision=d.revision
 LEFT JOIN stations s ON s.revision=p.revision AND s.id_impianto=p.id_impianto;
"""

def mills(s):
    try:
        n = Decimal(s.replace(",", ".")) * 1000
        return int(n) if n.is_finite() and n == n.to_integral_value() else None
    except (ValueError, ArithmeticError):
        return None

def mode(s):
    return int(s) if s in ("0", "1") else None

def timestamp(s):
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).isoformat(sep=" ")
        except ValueError:
            pass
    return None

def build_db(output, start=None, end=None):
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(output.suffix + ".tmp")
    temp.unlink(missing_ok=True)
    manifests = sorted((ROOT / "history").glob("*/*/*/*/manifest.json"))
    if not manifests:
        raise ValueError("No archived snapshots; run sync/backfill first")
    count = 0
    with sqlite3.connect(temp) as db:
        db.executescript(SCHEMA)
        for path in manifests:
            m = json.loads(path.read_text())
            day = m["extraction_date"]
            if (start and day < start) or (end and day > end):
                continue
            pair = [(path.parent/n).read_bytes() for n in NAMES]
            if any(digest(raw) != m["sha256"][n] for n,raw in zip(NAMES,pair)):
                raise ValueError(f"Invalid archive checksum: {path}")
            results = [read_csv(raw,i) for i,raw in enumerate(pair)]
            if any(x[0] != day for x in results):
                raise ValueError(f"Date mismatch: {path}")
            rev = m["revision"]
            p, s = [x[1] for x in results]
            db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?)",
                       (rev, day, m["observed_at"], m["source"], len(p), len(s)))
            db.executemany("INSERT INTO stations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           ((rev,i,int(r[0]),*r[1:]) for i,r in enumerate(s,1)))
            db.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?,?)",
                           ((rev,i,int(r[0]),r[1],r[2],mills(r[2]),mode(r[3]),r[4],timestamp(r[4]))
                            for i,r in enumerate(p,1)))
            for name, result in zip(NAMES,results):
                db.executemany("INSERT INTO import_issues VALUES (?,?,?,?,?,?)",
                               ((rev,name,*issue) for issue in result[2]))
            count += 1
        if count == 0:
            raise ValueError("No snapshot in selected date range")
        result = db.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise ValueError(result)
    temp.replace(output)
    print(f"SQLite created: {output}; {count} snapshots")

def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync")
    sub.add_parser("backfill")
    build = sub.add_parser("build-db")
    build.add_argument("--out", default="mimit.sqlite")
    build.add_argument("--from", dest="start", type=lambda s:date.fromisoformat(s).isoformat())
    build.add_argument("--to", dest="end", type=lambda s:date.fromisoformat(s).isoformat())
    args = parser.parse_args()
    if args.command == "sync":
        return sync()
    if args.command == "backfill":
        backfill()
        return 0
    build_db(args.out, args.start, args.end)
    return 0

if __name__ == "__main__":
    sys.exit(main())
