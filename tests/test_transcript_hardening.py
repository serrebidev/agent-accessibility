import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ADDTL = Path(__file__).resolve().parents[1] / "addon" / "globalPlugins" / "addtl"


def _load():
	package = "transcript_hardening_test_pkg"
	if package + ".commandCodeBackend" in sys.modules:
		return tuple(sys.modules[package + "." + n] for n in
			("transcriptBackend", "freebuffBackend", "commandCodeBackend", "freebuffStore"))
	stubs = {
		"api": {"getFocusObject": lambda: None, "getForegroundObject": lambda: None},
		"gui": {"mainFrame": None},
		"speech": {"cancelSpeech": lambda: None},
		"textInfos": {"POSITION_FIRST": "first"},
		"ui": {"message": lambda *_a: None},
		"wx": {"CallAfter": lambda fn, *args: fn(*args)},
		"logHandler": {"log": types.SimpleNamespace(
			info=lambda *_a, **_k: None, warning=lambda *_a, **_k: None)},
	}
	for name, attrs in stubs.items():
		module = sys.modules.get(name) or types.ModuleType(name)
		for key, value in attrs.items():
			module.__dict__.setdefault(key, value)
		sys.modules[name] = module
	pkg = types.ModuleType(package)
	pkg.__path__ = [str(ADDTL)]
	sys.modules[package] = pkg
	modules = []
	for name in ("transcriptBackend", "freebuffBackend", "commandCodeBackend", "freebuffStore"):
		spec = importlib.util.spec_from_file_location(package + "." + name, ADDTL / (name + ".py"))
		module = importlib.util.module_from_spec(spec)
		sys.modules[spec.name] = module
		spec.loader.exec_module(module)
		modules.append(module)
	return tuple(modules)


TRANSCRIPT, FREEBUFF, COMMAND, STORE = _load()


class HardeningTests(unittest.TestCase):

	def test_freebuff_connect_is_read_only_and_encodes_the_path(self):
		with tempfile.TemporaryDirectory() as tmp:
			folder = Path(tmp) / "proj ?#1"
			folder.mkdir()
			db = folder / "desktop-v2.db"
			con = sqlite3.connect(db)
			con.execute("CREATE TABLE t (x)")
			con.commit()
			con.close()
			con = STORE._connect(str(db))
			self.assertEqual(con.execute("SELECT count(*) FROM t").fetchone()[0], 0)
			with self.assertRaises(sqlite3.OperationalError):
				con.execute("INSERT INTO t VALUES (1)")
			con.close()
			missing = folder / "missing.db"
			with self.assertRaises(sqlite3.OperationalError):
				STORE._connect(str(missing))
			self.assertFalse(missing.exists())

	def test_py_launcher_keeps_dash_3_and_helper_failure_is_an_error(self):
		backend = FREEBUFF.FreebuffBackend()
		backend._dbg = lambda *_a: None
		calls = []

		def run(cmd, **_kwargs):
			calls.append(cmd)
			ok = cmd[:2] == ["py", "-3"]
			return types.SimpleNamespace(
				returncode=0 if ok else 1, stdout="{}", stderr="")

		with mock.patch.object(FREEBUFF.subprocess, "run", run), \
				mock.patch.object(FREEBUFF.glob, "glob", return_value=[]):
			self.assertEqual(backend._getPythonCommand(), ["py", "-3"])
			self.assertEqual(backend._runHelper(), {})
		self.assertEqual(calls[-1][:2], ["py", "-3"])
		backend._runHelper = lambda list_mode=False: None
		with tempfile.TemporaryDirectory() as tmp, \
				mock.patch.object(FREEBUFF, "_CONFIG_DIR", tmp):
			with self.assertRaises(RuntimeError):
				backend._readMessages()
			with self.assertRaises(RuntimeError):
				backend._readThreads()

	def test_non_object_jsonl_lines_do_not_wipe_the_transcript(self):
		backend = COMMAND.CommandCodeBackend()
		backend._dbg = lambda *_a: None
		lines = [
			'"just a string"', "42", '["a", "list"]',
			json.dumps({"type": "message", "message": "not a dict"}),
			json.dumps({"type": "message", "message": {"role": 7, "content": "x"}}),
			json.dumps({"type": "message", "message": {"role": "user", "content": [
				{"type": "text", "text": 5}, {"type": "text", "text": "hello"}]}}),
			json.dumps({"type": "message", "message": {"role": "assistant",
				"content": [{"type": "text", "text": "hi"}]}}),
		]
		with tempfile.TemporaryDirectory() as tmp:
			path = Path(tmp) / "t.jsonl"
			path.write_text("\n".join(lines), encoding="utf-8")
			messages = backend._parseTranscript(str(path))
		self.assertEqual([m["text"] for m in messages], ["hello", "hi"])

	def test_duplicate_thread_ids_keep_the_newest_transcript_once(self):
		backend = COMMAND.CommandCodeBackend()
		with tempfile.TemporaryDirectory() as tmp:
			paths = []
			for slug, mtime in (("a", 1000), ("b", 2000)):
				folder = Path(tmp) / slug
				folder.mkdir()
				path = folder / "same-id.jsonl"
				path.write_text("{}\n", encoding="utf-8")
				os.utime(path, (mtime, mtime))
				paths.append(str(path))
			with mock.patch.object(COMMAND, "_TRANSCRIPT_ROOTS", [tmp]):
				self.assertEqual(backend._transcriptPaths(), [("same-id", paths[1])])

	def test_activity_timestamps_accept_seconds_or_milliseconds(self):
		self.assertEqual(COMMAND._activitySeconds(1796900000), 1796900000.0)
		self.assertEqual(COMMAND._activitySeconds(1796900000000), 1796900000.0)
		self.assertEqual(COMMAND._activitySeconds("1796900000000"), 1796900000.0)
		self.assertEqual(COMMAND._activitySeconds("2026-12-10"), 0.0)
		self.assertEqual(COMMAND._activitySeconds(None), 0.0)

	def test_debug_log_rotates_at_the_cap(self):
		backend = TRANSCRIPT.TranscriptBackend()
		with tempfile.TemporaryDirectory() as tmp:
			backend._debugPath = str(Path(tmp) / "debug.log")
			Path(backend._debugPath).write_text("x" * 100, encoding="utf-8")
			with mock.patch.object(TRANSCRIPT, "_DEBUG_LOG_MAX_BYTES", 50):
				backend._dbg("fresh line")
			self.assertTrue(Path(backend._debugPath + ".1").exists())
			self.assertIn("fresh line", Path(backend._debugPath).read_text(encoding="utf-8"))
			self.assertLess(Path(backend._debugPath).stat().st_size, 50)


if __name__ == "__main__":
	unittest.main()
