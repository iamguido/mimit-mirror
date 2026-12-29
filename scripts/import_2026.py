#!/usr/bin/env python3
"""Backfill verified daily pairs from the official MIMIT quarterly archives."""
import argparse
import calendar
import hashlib
import re
import subprocess
import tarfile
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
import mimit

ARCHIVE_PAGE = "https://www.mimit.gov.it/index.php/it/open-data/elenco-dataset/carburanti-archivio-prezzi"
BASE = "https://opendatacarburanti.mise.gov.it/categorized"
CATEGORIES = ("prezzo_alle_8", "anagrafica_impianti_attivi")
YEAR = 2026

def quarter_days(q):
    start = date(YEAR, (q-1)*3+1, 1)
    end = date(YEAR, q*3, calendar.monthrange(YEAR,q*3)[1])
    return {(start+timedelta(days=i)).isoformat() for i in range((end-start).days+1)}

def fetch(url, path):
    subprocess.run(["curl","--fail","--location","--silent","--show-error",
                    "--retry","3","--retry-all-errors","--connect-timeout","30",
                    "--max-time","360","--retry-max-time","600",
                    "--max-filesize","262144000","--output",str(path),url],check=True)
    if path.stat().st_size == 0:
        raise ValueError("Empty download")

def extract_date(raw):
    line = mimit.decode(raw.splitlines()[0]).strip()
    match = re.fullmatch(r"Estrazione\s+del\s+(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})(?:\s*[|;]+)?",line,re.I)
    if not match:
        raise ValueError(f"Unrecognized extraction header: {line[:100]}")
    value=match.group(1)
    return (date.fromisoformat(value) if "-" in value else datetime.strptime(value,"%d/%m/%Y").date()).isoformat()

def inventory(path, out, expected):
    indexed={}; errors=[]
    out.mkdir(parents=True,exist_ok=True)
    # Stream individual entries. Do not extract paths or links from untrusted tar.
    with tarfile.open(path,"r|gz") as archive:
        for member in archive:
            if not member.isfile() or not member.name.lower().endswith((".csv",".txt")):
                continue
            if member.size>64*1024*1024 or member.size==0:
                errors.append({"file":member.name,"error":"Invalid member size"}); continue
            try:
                raw=archive.extractfile(member).read()
                day=extract_date(raw)
                if day not in expected:
                    raise ValueError(f"Extraction outside quarter: {day}")
                h=hashlib.sha256(raw).hexdigest()
                target=out/f"{day}-{h}.csv"
                target.write_bytes(raw)
                indexed.setdefault(day,{})[h]=target
            except (ValueError, IndexError, UnicodeError) as e:
                errors.append({"file":member.name,"error":str(e)})
    return indexed,errors

def coverage_outcome(imported_days, expected_days, unpaired, failed, archive_errors):
    """Only dates absent from both healthy source archives are non-fatal."""
    missing_source = [x["date"] for x in unpaired
                      if x["price_versions"] == 0 and x["station_versions"] == 0]
    technical_errors = bool(
        failed or archive_errors or len(missing_source) != len(unpaired)
        or imported_days == 0 or imported_days + len(missing_source) != expected_days
    )
    return missing_source, technical_errors

def report_coverage(q, status):
    missing_source, technical_errors = coverage_outcome(
        status["imported_days"], status["expected_days"], status["unpaired"],
        status["failed"], status["archive_errors"])
    print(f"Q{q}: {status['imported_days']}/{status['expected_days']} imported", flush=True)
    if missing_source:
        print(f"::warning::Q{q}: dates absent from both source archives: {', '.join(missing_source)}", flush=True)
    if technical_errors:
        print(f"::error::Q{q}: incomplete/ambiguous pairs, archive errors, import errors or invalid coverage; inspect manifest", flush=True)
    return 2 if technical_errors else 0

def check_recorded(q):
    """Check existing import coverage without downloading quarterly archives."""
    import json
    status_path = mimit.ROOT / "history" / "_imports" / f"{YEAR}-Q{q}.json"
    if not status_path.exists():
        print(f"::error::Q{q}: no recorded import manifest")
        return 1
    status = json.loads(status_path.read_text())
    if status.get("expected_days") != len(quarter_days(q)) or status.get("quarter") != q or status.get("year") != YEAR:
        print(f"::error::Q{q}: invalid recorded coverage metadata")
        return 1
    if status["result"] == "not_yet_published" and q == 4:
        print(f"Q{q}: {status['reason']}")
        return 0
    if status["result"] not in ("complete", "partial"):
        print(f"::error::Q{q}: {status['result']}")
        return 1
    return report_coverage(q, status)

def import_quarter(q):
    expected=quarter_days(q)
    status_path=mimit.ROOT/"history"/"_imports"/f"{YEAR}-Q{q}.json"
    import json
    if status_path.exists():
        prior=json.loads(status_path.read_text())
        if prior.get("result")=="complete":
            # Never repeat a completed quarter on every scheduled run.
            print(f"Q{q} already complete")
            return 0
    urls=[f"{BASE}/{c}/{YEAR}/{YEAR}_{q}_tr.tar.gz" for c in CATEGORIES]
    status={"quarter":q,"year":YEAR,"checked_at":mimit.now(),"urls":urls,"expected_days":len(expected)}
    if q==4 and mimit.today()<=date(YEAR,12,31):
        status.update(result="not_yet_published",reason="Quarter not closed")
        mimit.write_json(status_path,status);return 0
    try:
        with tempfile.TemporaryDirectory(prefix=f"mimit-q{q}-") as d:
            temp=Path(d)
            if q==4:
                # The fourth-quarter URL is used only when listed by the Ministry.
                page=temp/"page.html";fetch(ARCHIVE_PAGE,page)
                html=page.read_text(errors="replace")
                if not all(url in html or url.split(BASE)[1] in html for url in urls):
                    status.update(result="not_yet_published",reason="Quarter not listed on official archive page")
                    mimit.write_json(status_path,status);return 0
            indexes=[];errors=[]
            for i,url in enumerate(urls):
                tar=temp/f"{i}.tar.gz";fetch(url,tar)
                idx,err=inventory(tar,temp/f"csv-{i}",expected)
                indexes.append(idx);errors.extend({"category":CATEGORIES[i],**x} for x in err)
                print(f"Q{q} {CATEGORIES[i]}: {len(idx)} extraction days",flush=True)
            imported=[];unpaired=[];failed=[]
            for day in sorted(expected):
                candidates=[idx.get(day,{}) for idx in indexes]
                if not all(len(c)==1 for c in candidates):
                    unpaired.append({"date":day,"price_versions":len(candidates[0]),"station_versions":len(candidates[1])})
                    continue
                try:
                    pair=[next(iter(c.values())).read_bytes() for c in candidates]
                    meta=mimit.archive(pair,mimit.now(),f"official-mimit-quarterly:{YEAR}-Q{q}")
                    imported.append({"date":day,"revision":meta["revision"],"rows":meta["rows"],"quality":meta.get("quality",{})})
                except (ValueError,OSError) as e:
                    failed.append({"date":day,"reason":str(e)})
            missing_source, technical_errors = coverage_outcome(
                len(imported), len(expected), unpaired, failed, errors)
            status.update(result="complete" if len(imported)==len(expected) and not technical_errors else "partial",
                          imported_days=len(imported),imported=imported,unpaired=unpaired,failed=failed,archive_errors=errors,
                          missing_source_days=missing_source,technical_errors=technical_errors)
            mimit.write_json(status_path,status)
            return report_coverage(q,status)
    except (OSError,ValueError,tarfile.TarError,subprocess.CalledProcessError) as e:
        status.update(result="download_or_archive_error",error=str(e))
        mimit.write_json(status_path,status)
        print(f"::error::Q{q}: {e}")
        return 1

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--quarter",type=int,choices=(1,2,3,4),required=True)
    p.add_argument("--check-recorded",action="store_true",help="Validate recorded coverage without downloads")
    args=p.parse_args()
    raise SystemExit(check_recorded(args.quarter) if args.check_recorded else import_quarter(args.quarter))
