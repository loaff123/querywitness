"""Bundle files must preserve their data and obey their own reader's limit."""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from querywitness.artifacts import (
    MAX_JSON_BYTES,
    build_witness,
    load_json,
    replay,
    sql_fixture,
    write_bundle,
)
from querywitness.schema import Schema


def expanded_text_schema():
    # JSON escapes each valid one-byte control character as six ASCII bytes.
    return Schema.from_dict(
        {
            "tables": [
                {
                    "name": "t",
                    "columns": [
                        {
                            "name": f"x{i}",
                            "type": "TEXT",
                            "nullable": False,
                            "domain": ["\x01" * 4096],
                        }
                        for i in range(32)
                    ],
                }
            ]
        }
    )


class BundleIOTests(unittest.TestCase):
    def test_oversized_witness_is_rejected_before_creating_output(self):
        schema = expanded_text_schema()
        instance = {"t": [["\x01" * 4096] * 32 for _ in range(12)]}
        witness = build_witness(
            schema, instance, "SELECT * FROM t", "SELECT * FROM t WHERE 0"
        )
        self.assertEqual(replay(witness)["status"], "reproduced")
        payload = (
            json.dumps(witness, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        )
        self.assertGreater(len(payload.encode("utf-8")), MAX_JSON_BYTES)
        with tempfile.TemporaryDirectory() as root:
            destination = Path(root) / "new-parent" / "bundle"
            with self.assertRaisesRegex(ValueError, "Witness JSON.*16000000"):
                write_bundle(witness, destination)
            self.assertFalse(destination.parent.exists())

    def test_writer_and_reader_share_the_exact_utf8_byte_boundary(self):
        schema = Schema.from_dict(
            {"tables": [{"name": "t", "columns": [{"name": "x", "type": "TEXT"}]}]}
        )
        witness = build_witness(schema, {"t": [["é"]]}, "SELECT x FROM t", "SELECT 1")
        payload = (
            json.dumps(witness, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        ).encode("utf-8")
        self.assertGreater(len(payload), len(payload.decode("utf-8")))
        with tempfile.TemporaryDirectory() as root:
            destination = Path(root) / "bundle"
            with (
                patch("querywitness.artifacts.MAX_JSON_BYTES", len(payload) - 1),
                self.assertRaisesRegex(ValueError, "Witness JSON"),
            ):
                write_bundle(witness, destination)
            self.assertFalse(destination.exists())
            with patch("querywitness.artifacts.MAX_JSON_BYTES", len(payload)):
                write_bundle(witness, destination)
                self.assertEqual(load_json(destination / "witness.json"), witness)
            self.assertEqual((destination / "witness.json").read_bytes(), payload)

    def test_fixture_bytes_and_text_values_survive_windows_newlines(self):
        schema = Schema.from_dict(
            {"tables": [{"name": "t", "columns": [{"name": "x", "type": "TEXT"}]}]}
        )
        instance = {"t": [["LF\nvalue"], ["CR\rvalue"], ["CRLF\r\nvalue"]]}
        witness = build_witness(
            schema,
            instance,
            "SELECT 'LF\nvalue' FROM t",
            "SELECT 'CRLF\r\nvalue' FROM t",
        )
        original_open = io.open

        def windows_open(
            file,
            mode="r",
            buffering=-1,
            encoding=None,
            errors=None,
            newline=None,
            closefd=True,
            opener=None,
        ):
            # Use real TextIOWrapper translation to exercise Windows' default
            # even on Linux. Binary writes and explicit newline rules are intact.
            if (
                "b" not in mode
                and any(flag in mode for flag in "wax")
                and newline is None
            ):
                newline = "\r\n"
            return original_open(
                file, mode, buffering, encoding, errors, newline, closefd, opener
            )

        with tempfile.TemporaryDirectory() as root:
            first, second = Path(root) / "first", Path(root) / "second"
            write_bundle(witness, first)
            with patch("pathlib.io.open", side_effect=windows_open):
                write_bundle(witness, second)
            fixture = (second / "fixture.sql").read_bytes()
            self.assertEqual(fixture, sql_fixture(witness).encode("utf-8"))
            for name in ("witness.json", "fixture.sql", "report.html"):
                self.assertEqual(
                    (first / name).read_bytes(), (second / name).read_bytes()
                )
            db = sqlite3.connect(":memory:")
            try:
                db.executescript(fixture.decode("utf-8"))
                self.assertEqual(
                    db.execute("SELECT x FROM t").fetchall(),
                    [tuple(row) for row in instance["t"]],
                )
                self.assertEqual(
                    db.execute(witness["reference"]).fetchall(), [("LF\nvalue",)] * 3
                )
                self.assertEqual(
                    db.execute(witness["candidate"]).fetchall(),
                    [("CRLF\r\nvalue",)] * 3,
                )
            finally:
                db.close()

    def test_cli_minimal_witness_over_reader_limit_preserves_inputs(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            inputs = {
                root / "schema.json": json.dumps(
                    expanded_text_schema().to_dict()
                ).encode(),
                root / "reference.sql": (
                    b"SELECT * FROM t WHERE EXISTS "
                    b"(SELECT COUNT(*) FROM t HAVING COUNT(*) >= 12)"
                ),
                root / "candidate.sql": b"SELECT * FROM t WHERE 0",
            }
            for path, payload in inputs.items():
                path.write_bytes(payload)
            destination = root / "new-parent" / "bundle"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "querywitness",
                    "search",
                    *map(str, inputs),
                    "--out",
                    str(destination),
                    "--trials",
                    "1",
                    "--seed",
                    "2",
                    "--max-rows",
                    "12",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("Witness JSON", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertFalse(destination.parent.exists())
            for path, payload in inputs.items():
                self.assertEqual(path.read_bytes(), payload)
