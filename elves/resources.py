"""Minute samples of the Studio's bhose service, independent of dashboard traffic."""
from __future__ import annotations

import ctypes
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

INTERVAL = 60
DAY = 24 * 3600
SCHEMA = """CREATE TABLE IF NOT EXISTS samples (
    at INTEGER PRIMARY KEY, started INTEGER, connected INTEGER, received INTEGER,
    db_bytes INTEGER, processes TEXT, memory INTEGER, written INTEGER
)"""


def _path(cfg):
    return Path(cfg["paths"]["db"]).with_name("bhose-resources.sqlite3")


def _usage(pid):
    # Darwin's rusage_info_v2 starts with a 16-byte UUID, followed by 18 uint64s.
    # Slots here include the two words occupied by the UUID.
    info = (ctypes.c_uint64 * 20)()
    proc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    if proc.proc_pid_rusage(pid, 2, ctypes.byref(info)):
        raise OSError(ctypes.get_errno(), "Process usage unavailable")
    return info[10], info[9], info[19]  # start time, physical footprint, bytes written


def _processes(count):
    """Get both PIDs from launchd, never from a service-supplied response."""
    if sys.platform != "darwin":
        return None, None, None
    starts = []
    memory = written = 0
    for i in range(count):
        job = f"gui/{os.getuid()}/com.nightelves.studio.bhose.{i}"
        result = subprocess.run(["/bin/launchctl", "print", job], text=True, capture_output=True, timeout=3)
        pid = re.search(r"(?m)^\s*pid = (\d+)$", result.stdout)
        if result.returncode or not pid:
            raise OSError("bhose process unavailable")
        start, size, writes = _usage(int(pid[1]))
        starts.append(str(start))
        memory += size
        written += writes
    return ",".join(starts), memory, written


def _stats(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/api/stats")
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("Stats unavailable")
        data = json.loads(response.read(65536))
        counters = data["started_at_ms"], data["download_bytes"], data["store"]["db_bytes"]
        if not all(type(v) is int and 0 <= v < 2**63 for v in counters):
            raise ValueError("Invalid resource counters")
        return counters[0], data["jetstream"]["connected"] is True, counters[1], counters[2]
    finally:
        conn.close()


def collect(cfg):
    profile = cfg["services"]["bhose"]
    port = urlsplit(profile["checks"][0]).port
    try:
        stats = _stats(port)
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        stats = (None,) * 4
    try:
        processes = _processes(len(profile["entries"]))
    except (OSError, subprocess.TimeoutExpired):
        processes = (None,) * 3
    at = int(time.time())
    with closing(sqlite3.connect(_path(cfg), timeout=1)) as conn, conn:
        conn.execute(SCHEMA)
        conn.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?)", (at, *stats, *processes))
        conn.execute("DELETE FROM samples WHERE at < ?", (at - DAY - 2 * INTERVAL,))


def monitor(cfg):
    while True:
        try:
            collect(cfg)
        except Exception as exc:
            # The web server and future samples must survive a failed measurement.
            print(f"bhose resource sample failed ({type(exc).__name__})", flush=True)
        time.sleep(INTERVAL)


def history(cfg, now):
    """Convert cumulative counters to rates only between adjacent samples of the same process."""
    if not cfg.get("services", {}).get("bhose"):
        return None
    path = _path(cfg)
    blank = dict(status="waiting", latest=None, minutes=[], hours=[])
    if not path.exists():
        return blank
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM samples WHERE at BETWEEN ? AND ? ORDER BY at",
                                (now - DAY - 2 * INTERVAL, now)).fetchall()
    except sqlite3.Error:
        return {**blank, "status": "unavailable"}
    return summarize(rows, now)


def summarize(rows, now):
    hours = {}
    minutes = []
    prev = latest = None
    for row in rows:
        at = row["at"]
        if at <= now - DAY:
            prev = row
            continue
        seconds = at - prev["at"] if prev else 0
        # The web service samples immediately on restart. A two-second
        # interval can fall entirely between SQLite writes. Keep the prior
        # baseline for the next full interval unless the service changed.
        if (0 < seconds < INTERVAL // 2 and latest is not None
                and all(row[k] == prev[k] for k in ("started", "processes", "connected"))):
            continue

        def delta(key, identity):
            if (0 < seconds <= 2 * INTERVAL and row[identity] is not None
                    and row[identity] == prev[identity] and row[key] >= prev[key]):
                return row[key] - prev[key]

        received = delta("received", "started")
        written = delta("written", "processes")
        latest = dict(at=at, memory_bytes=row["memory"], db_bytes=row["db_bytes"],
                      download_mbps=received * 8 / seconds / 1e6 if received is not None else None,
                      write_bps=written / seconds if written is not None else None)
        if at > now - 3600:
            minutes.append(latest)
        hour = at - at % 3600
        h = hours.setdefault(hour, dict(at=hour, downloaded_bytes=None, written_bytes=None,
                                        peak_memory_bytes=None, db_bytes=None, download_seconds=0,
                                        write_seconds=0))
        if received is not None:
            h["downloaded_bytes"] = (h["downloaded_bytes"] or 0) + received
            h["download_seconds"] += seconds
        if written is not None:
            h["written_bytes"] = (h["written_bytes"] or 0) + written
            h["write_seconds"] += seconds
        if row["memory"] is not None:
            h["peak_memory_bytes"] = max(h["peak_memory_bytes"] or 0, row["memory"])
        if row["db_bytes"] is not None:
            h["db_bytes"] = row["db_bytes"]
        prev = row
    if not latest:
        status = "waiting"
    elif now - latest["at"] > 2 * INTERVAL:
        status = "stale"
    elif prev["connected"] is None:
        status = "unavailable"
    else:
        status = "connected" if prev["connected"] else "disconnected"
    return dict(status=status, as_of=now, latest=latest, minutes=minutes, hours=list(hours.values()))
