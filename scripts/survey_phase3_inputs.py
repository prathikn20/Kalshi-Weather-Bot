"""Bounded, read-only NOAA archive research; never fits or scores a forecast.

Use a persistent --root under state/phase3-input-survey. The 500 object attempts
and decimal 5 GB response-body budget include retained failed attempts and LIST
responses. Cached responses do not incur new requests. No credentials are used.
"""

import argparse
import hashlib
import json
import sqlite3
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
OBJECT_LIMIT = 500
BYTE_LIMIT = 5_000_000_000


def availability_status(modified, cycle, decision):
    """Classify source timestamps without backdating a late archive upload."""
    if any(t.tzinfo is None or t.utcoffset() is None for t in (modified, cycle, decision)):
        raise ValueError("Survey timestamps must be timezone-aware")
    if modified - cycle > timedelta(hours=24):
        return "later re-upload; historical availability unknown"
    return "listed before decision" if modified <= decision else "published after decision"


class Survey:
    def __init__(self, root, *, open_url=urlopen):
        self.root, self.open_url = Path(root), open_url
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "responses").mkdir(exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(
            self.root / "requests.sqlite", check_same_thread=False, isolation_level=None, timeout=60
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, kind TEXT, url TEXT, "
            "range_header TEXT, reservation INTEGER, bytes INTEGER, status INTEGER, "
            "file TEXT, headers TEXT, error TEXT)"
        )

    def fetch(self, url, *, kind="listing", byte_range=None, max_bytes=1_000_000):
        if kind not in {"listing", "object"} or max_bytes < 0:
            raise ValueError("Invalid request budget")
        identity = hashlib.sha256(json.dumps([url, byte_range]).encode()).hexdigest()
        with self.lock:
            # BEGIN IMMEDIATE makes the reservation atomic across processes too.
            self.db.execute("BEGIN IMMEDIATE")
            try:
                old = self.db.execute(
                    "SELECT file,error,status FROM requests WHERE key=?", (identity,)
                ).fetchone()
                if old and old[0] is not None and not old[1]:
                    self.db.commit()
                    return (self.root / old[0]).read_bytes()
                if old:
                    if old[2] is not None:
                        raise RuntimeError("An archived HTTP failure requires review")
                    self.db.execute(
                        "UPDATE requests SET key=? WHERE key=?",
                        (identity + "-failed-" + str(time.time_ns()), identity),
                    )
                reads, reserved = self.db.execute(
                    "SELECT SUM(CASE WHEN kind='object' THEN 1 ELSE 0 END),SUM(reservation) "
                    "FROM requests"
                ).fetchone()
                # Reserve the extra byte used to detect oversized responses.
                allowance = max_bytes + 1
                if (reads or 0) + (kind == "object") > OBJECT_LIMIT:
                    raise RuntimeError("Survey object-read cap exceeded")
                if (reserved or 0) + allowance > BYTE_LIMIT:
                    raise RuntimeError("Survey byte cap exceeded")
                self.db.execute(
                    "INSERT INTO requests(key,kind,url,range_header,reservation) VALUES(?,?,?,?,?)",
                    (identity, kind, url, byte_range, allowance),
                )
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        headers = {
            "User-Agent": "Kalshi-Weather-Bot survey (github.com/prathikn20/Kalshi-Weather-Bot)"
        }
        if byte_range:
            headers["Range"] = byte_range
        response_started = False
        try:
            try:
                response = self.open_url(Request(url, headers=headers), timeout=60)
            except HTTPError as error:
                response = error
            with response:
                response_started = True
                if byte_range and response.status != 206:
                    raise ValueError("Server ignored requested byte range")
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ValueError("Response exceeded its reserved byte budget")
                status, metadata = response.status, dict(response.headers)
            relative = "responses/" + identity + ".bin"
            temporary = self.root / (relative + ".partial")
            temporary.write_bytes(body)
            temporary.replace(self.root / relative)
            error = None if status in {200, 206} else f"HTTP {status}"
            with self.lock:
                self.db.execute(
                    "UPDATE requests SET reservation=?,bytes=?,status=?,file=?,headers=?,error=? "
                    "WHERE key=?",
                    (len(body), len(body), status, relative, json.dumps(metadata), error, identity),
                )
            if error:
                raise RuntimeError(error)
            return body
        except Exception as error:
            with self.lock:
                if isinstance(error, URLError) and not response_started:
                    # A failed connection has no downloaded response body.
                    self.db.execute(
                        "UPDATE requests SET reservation=0,bytes=0,error=? WHERE key=?",
                        (str(error), identity),
                    )
                else:
                    # Unknown partial reads keep their full conservative allowance.
                    self.db.execute(
                        "UPDATE requests SET error=? WHERE key=?", (str(error), identity)
                    )
            raise

    def listing(self, bucket, prefix, *, delimiter=None, max_keys=1000):
        params = {"list-type": 2, "prefix": prefix, "max-keys": max_keys}
        if delimiter:
            params["delimiter"] = delimiter
        objects, prefixes = [], []
        while True:
            body = self.fetch("https://" + bucket + ".s3.amazonaws.com/?" + urlencode(params))
            tree = ET.fromstring(body)
            objects.extend(
                {
                    key: item.find("s:" + key, NS).text
                    for key in ("Key", "LastModified", "Size", "ETag")
                }
                for item in tree.findall("s:Contents", NS)
            )
            prefixes.extend(
                item.find("s:Prefix", NS).text for item in tree.findall("s:CommonPrefixes", NS)
            )
            if tree.find("s:IsTruncated", NS).text != "true":
                break
            params["continuation-token"] = tree.find("s:NextContinuationToken", NS).text
        return {"objects": objects, "prefixes": prefixes}

    def object(self, bucket, key, *, byte_range=None, max_bytes=1_000_000):
        return self.fetch(
            "https://" + bucket + ".s3.amazonaws.com/" + quote(key, safe="/"),
            kind="object",
            byte_range=byte_range,
            max_bytes=max_bytes,
        )

    def counts(self):
        return [
            dict(zip(("kind", "requests", "bytes", "errors"), row, strict=True))
            for row in self.db.execute(
                "SELECT kind,COUNT(*),SUM(bytes),"
                "SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM requests GROUP BY kind"
            )
        ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(Survey(args.root).counts(), indent=2))


if __name__ == "__main__":
    main()
