"""Time backup and recovery with a 16 MiB synthetic payload in each database."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time
import unittest

from test_live import ADMIN, PG_PASS, Stack


@unittest.skipUnless(os.getenv("MATRIX_MANAGER_LIVE") == "1" and os.getenv("MATRIX_MANAGER_BENCHMARK") == "1",
                     "requires isolated Docker fixtures and explicit benchmark opt-in")
class BackupBenchmarks(unittest.TestCase):
    def test_backup_and_recovery_with_a_synthetic_payload(self):
        for postgres in (False, True):
            with self.subTest(postgres=postgres):
                source = Stack(self)
                source.start(postgres=postgres)
                args = []
                if postgres:
                    source.psql("synapse", "CREATE TABLE backup_probe(id int PRIMARY KEY, payload bytea)")
                    source.psql("synapse", """
                        INSERT INTO backup_probe
                        SELECT id, decode(string_agg(md5(id::text || ':' || part::text), '' ORDER BY part), 'hex')
                        FROM generate_series(1,256) AS ids(id)
                        CROSS JOIN generate_series(1,4096) AS chunks(part)
                        GROUP BY id
                    """)
                    password = source.private("backup-password", PG_PASS)
                    args = ["--pg-container", source.pg, "--db-password-file", str(password), "--allow-insecure-db"]
                else:
                    with closing(sqlite3.connect(source.directory / "homeserver.db")) as db:
                        db.execute("CREATE TABLE backup_probe(id INTEGER PRIMARY KEY, payload BLOB)")
                        db.executemany("INSERT INTO backup_probe VALUES (?, ?)",
                                       ((value, os.urandom(65536)) for value in range(1, 257)))
                        db.commit()
                before_backup = time.monotonic()
                result = source.cli("backup", "--directory", str(source.directory / "archives"), *args,
                                    authentication=False)
                backup_seconds = time.monotonic() - before_backup
                before_recovery = time.monotonic()
                recovered = Stack(self)
                recovered.start(postgres=postgres, restore_from=result["backup"])
                self.assertTrue(recovered.cli("info", ADMIN)["account"]["admin"])
                if postgres:
                    size = int(recovered.psql("synapse", "SELECT sum(octet_length(payload)) FROM backup_probe"))
                else:
                    with closing(sqlite3.connect(recovered.directory / "homeserver.db")) as db:
                        size = db.execute("SELECT sum(length(payload)) FROM backup_probe").fetchone()[0]
                self.assertEqual(size, 16 * 1024 * 1024)
                print(f"{result['database']} input={size} archive={Path(result['backup']).stat().st_size} "
                      f"backup={backup_seconds:.2f}s recovery={time.monotonic() - before_recovery:.2f}s")
