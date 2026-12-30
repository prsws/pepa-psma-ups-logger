"""Tests for psma_ups_logger. Run from the repo root:

    python3 -m unittest discover -s tests -v

Most tests need only Python and psycopg2. The database test runs only when
PSMA_TEST_DSN points at a throwaway psma database built from schema.sql,
for example: PSMA_TEST_DSN="host=127.0.0.1 dbname=psma user=psma_ups password=..."
"""
import importlib.util
import json
import os
import pathlib
import shutil
import socketserver
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATE = tempfile.mkdtemp(prefix="psma-test-")
RUN = tempfile.mkdtemp(prefix="psma-test-run-")
os.environ.update(
    STATE_DIR=STATE,
    RUNTIME_DIRECTORY=RUN,
    UPS_NAME="testups",
    PG_DSN=os.environ.get("PSMA_TEST_DSN", "dbname=not_used"),
)
_spec = importlib.util.spec_from_file_location("lg", ROOT / "psma_ups_logger.py")
lg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lg)


def tearDownModule():
    shutil.rmtree(STATE, ignore_errors=True)
    shutil.rmtree(RUN, ignore_errors=True)


class Clean(unittest.TestCase):
    def setUp(self):
        for folder in (STATE, RUN):
            for f in pathlib.Path(folder).iterdir():
                f.unlink()


class OnBattery(unittest.TestCase):
    def test_cases(self):
        cases = {
            "OL": False, "OL CHRG": False, "OL DISCHRG": False, "": False, None: False,
            "OB": True, "OB DISCHRG": True, "OB LB": True, "LB": True, "DISCHRG": True,
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                self.assertEqual(lg.on_battery(status), expected)


class StatusEvents(unittest.TestCase):
    def test_no_event_without_change(self):
        self.assertEqual(lg.status_events(None, "OL", "S", lg.now_utc()), [])
        self.assertEqual(lg.status_events("OL", "OL", "S", lg.now_utc()), [])

    def test_names(self):
        cases = [("OL", "OB DISCHRG", "power_lost"), ("OB DISCHRG", "OL CHRG", "power_restored"),
                 ("OB DISCHRG", "OB DISCHRG LB", "low_battery"), ("OL", "OL RB", "replace_battery"),
                 ("OL", "OL CHRG", "status_change")]
        for old, new, name in cases:
            with self.subTest(old=old, new=new):
                (ev,) = lg.status_events(old, new, "S", lg.now_utc())
                self.assertEqual(ev["event"], name)


class RecordIds(unittest.TestCase):
    def test_every_event_has_its_own_id(self):
        ids = {lg.make_event("x", "S")["rec_id"] for _ in range(100)}
        self.assertEqual(len(ids), 100)


class TornLines(Clean):
    def test_new_line_is_not_glued_to_a_torn_one(self):
        lg.append_line(lg.PENDING_FILE, lg.make_event("a", "S"))
        with open(lg.PENDING_FILE, "a") as f:
            f.write('{"kind":"event","rec_id":"half-writ')   # power cut mid-write
        lg.append_line(lg.PENDING_FILE, lg.make_event("c", "S"))
        lines = pathlib.Path(lg.PENDING_FILE).read_text().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[2])["event"], "c")

    def test_read_pending_sets_unreadable_lines_aside(self):
        lg.append_line(lg.PENDING_FILE, lg.make_event("a", "S"))
        with open(lg.PENDING_FILE, "a") as f:
            f.write('not json\n["a list"]\n{"kind":"unknown"}\n')
        lg.append_line(lg.PENDING_FILE, lg.make_event("b", "S"))
        good, bad = lg.read_pending()
        self.assertEqual([r["event"] for r in good], ["a", "b"])
        self.assertEqual(len(bad), 3)


class Nut(socketserver.ThreadingTCPServer):
    """A stand-in NUT server that gives every caller the same reply."""
    allow_reuse_address = daemon_threads = True

    def __init__(self, reply):
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(reply)
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()


NO_UPS = b"ERR DRIVER-NOT-CONNECTED\n"
ONE_UPS = b'BEGIN LIST VAR testups\nVAR testups ups.status "OL"\nEND LIST VAR testups\n'


class Heartbeat(Clean):
    """The real loop, for a few turns, with the waiting and Postgres taken out."""
    OLD = 1_000_000  # a time long ago, put on the file after each turn

    def setUp(self):
        super().setUp()
        self.file = pathlib.Path(RUN, "heartbeat")
        self.said, self.stored = [], []

    def turns(self, wanted=3, between=lambda n: None):
        """Run the loop for `wanted` turns. For each one, whether the file moved before the wait."""
        moved = []

        def wait(_seconds, _t0):
            moved.append(self.file.exists() and self.file.stat().st_mtime > self.OLD)
            if self.file.exists():
                os.utime(self.file, (self.OLD, self.OLD))
            between(len(moved))
            lg.RUNNING = len(moved) < wanted

        def write(_store, records):
            self.stored += records
            return True

        lg.RUNNING = True
        with mock.patch.multiple(lg, _sleep=wait, boot_time=lg.now_utc, log=self.said.append), \
                mock.patch.object(lg.Store, "write", write), mock.patch.object(lg.signal, "signal"):
            lg.main()
        return moved

    def nut(self, reply):
        server = Nut(reply)
        self.addCleanup(server.close)
        port = mock.patch.object(lg, "NUT_PORT", server.server_address[1])
        port.start()
        self.addCleanup(port.stop)
        return server

    def about_the_heartbeat(self):
        return [line for line in self.said if "heartbeat" in line]

    def test_it_moves_on_every_turn_when_a_ups_is_read(self):
        self.nut(ONE_UPS)
        self.assertEqual(self.turns(), [True] * 3)
        self.assertEqual(self.file.read_bytes(), b"")  # its own time is the message
        self.assertEqual(self.about_the_heartbeat(), [])

    def test_it_moves_on_every_turn_while_nut_has_no_ups(self):
        self.nut(NO_UPS)
        self.assertEqual(self.turns(), [True] * 3)

    def test_it_moves_on_every_turn_while_nut_is_down(self):
        self.nut(NO_UPS).close()
        self.assertEqual(self.turns(), [True] * 3)

    def test_a_turn_that_does_not_finish_leaves_it_alone(self):
        """Or a logger that crashes and is restarted every 10 s would look healthy."""
        self.nut(ONE_UPS)
        with mock.patch.object(lg, "save_state", side_effect=[None, OSError("disk full")]):
            with self.assertRaises(OSError):
                self.turns()
        self.assertTrue([r for r in self.stored if r["kind"] == "reading"])
        self.assertFalse(self.file.exists())

    def test_a_folder_that_fails_does_not_stop_the_recording(self):
        self.nut(ONE_UPS)
        there, gone = pathlib.Path(RUN), pathlib.Path(RUN + "-gone")
        there.rename(gone)
        self.addCleanup(lambda: gone.exists() and gone.rename(there))
        moved = self.turns(5, lambda n: gone.rename(there) if n == 3 else None)
        self.assertEqual(moved, [False] * 3 + [True] * 2)
        self.assertEqual(len([r for r in self.stored if r["kind"] == "reading"]), 5)
        failed, back = self.about_the_heartbeat()  # once each, not on every turn
        self.assertIn("No such file", failed)
        self.assertIn("again", back)

    def test_without_the_folder_it_says_so_once_and_records(self):
        self.nut(ONE_UPS)
        with mock.patch.object(lg, "HEARTBEAT_FILE", None):
            self.assertEqual(self.turns(), [False] * 3)
        self.assertEqual(len([r for r in self.stored if r["kind"] == "reading"]), 3)
        self.assertEqual(len(self.about_the_heartbeat()), 1)


@unittest.skipUnless(os.environ.get("PSMA_TEST_DSN"), "set PSMA_TEST_DSN to run the database test")
class Database(Clean):
    def test_drain_quarantine_and_no_duplicates(self):
        import psycopg2
        e1, e2 = lg.make_event("test_a", "S"), lg.make_event("test_b", "S")
        lg.append_line(lg.PENDING_FILE, e1)
        with open(lg.PENDING_FILE, "a") as f:
            f.write('{"torn')
        self.assertTrue(lg.Store().write([e2]))
        self.assertFalse(os.path.exists(lg.PENDING_FILE))
        self.assertIn("torn", pathlib.Path(lg.UNREADABLE_FILE).read_text())
        # crash after commit: the same records are sent again
        lg.append_line(lg.PENDING_FILE, e1)
        self.assertTrue(lg.Store().write([e2]))
        with psycopg2.connect(lg.PG_DSN) as c, c.cursor() as cur:
            cur.execute("SELECT count(*) FROM ups.event WHERE rec_id IN (%s, %s)",
                        (e1["rec_id"], e2["rec_id"]))
            self.assertEqual(cur.fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
