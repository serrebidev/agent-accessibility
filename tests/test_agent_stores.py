import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path


HELPER = Path(__file__).resolve().parents[1] / 'addon/globalPlugins/addtl/agentStores.py'


def load_helper():
    spec = importlib.util.spec_from_file_location('agent_stores_test', HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = load_helper()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)


    def test_codex_reads_migrated_history_and_excludes_subagents(self):
        root = self.home / '.codex'
        root.mkdir()
        with sqlite3.connect(root / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at INTEGER, '
                       'rollout_path TEXT, source TEXT, archived INTEGER)')
            db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?)', [
                ('main', 'Main', '/project', 2, '', 'cli', 0),
                ('child', 'Child', '/project', 3, '', '{"subagent":{}}', 0),
                ('old', 'Old', '/project', 1, '', 'cli', 1)])
        db.close()
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('CREATE TABLE thread_items (thread_id TEXT, rollout_ordinal INTEGER, item_json TEXT)')
            db.executemany('INSERT INTO thread_items VALUES (?,?,?)', [
                ('main', 2, json.dumps({'type': 'agentMessage', 'text': 'Answer'})),
                ('main', 1, json.dumps({'type': 'userMessage', 'content': [{'text': 'Question'}]}))])
        db.close()
        sessions = root / 'sessions'
        sessions.mkdir()
        for sid in ('old', 'child'):
            (sessions / (sid + '.jsonl')).write_text(json.dumps({
                'type': 'session_meta', 'payload': {'id': sid, 'source': 'cli'}}), encoding='utf-8')
        threads = self.store.local_threads('codex', self.home)
        self.assertEqual([t['id'] for t in threads], ['main'])
        self.assertEqual([m['text'] for m in self.store.local_messages('codex', threads[0])],
                         ['Question', 'Answer'])
        baseline = self.store.codex_changes(self.home, None)
        self.assertEqual(baseline['items'], [])
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('INSERT INTO thread_items VALUES (?,?,?)',
                       ('main', 3, json.dumps({'type': 'agentMessage', 'text': 'Finished', 'phase': 'final_answer'})))
        db.close()
        updates = self.store.codex_changes(self.home, baseline['cursors'])
        self.assertEqual([item['text'] for item in updates['items']], ['Finished'])
        self.assertEqual(updates['items'][0]['phase'], 'final_answer')
        self.assertEqual(self.store.codex_changes(self.home, updates['cursors'])['items'], [])


    def test_codex_streaming_completion_is_read_when_ordinal_does_not_change(self):
        root = self.home / '.codex'
        root.mkdir()
        with sqlite3.connect(root / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at INTEGER, '
                       'rollout_path TEXT, source TEXT, archived INTEGER)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)', ('main', 'Main', '', 1, '', 'cli', 0))
        db.close()
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('CREATE TABLE thread_items (thread_id TEXT, rollout_ordinal INTEGER, '
                       'updated_at_ordinal INTEGER, completed_at_ms INTEGER, item_json TEXT)')
            db.execute('INSERT INTO thread_items VALUES (?,?,?,?,?)', ('main', 1, 1, None,
                       json.dumps({'type': 'agentMessage', 'text': 'Partial', 'phase': 'final_answer'})))
        db.close()
        baseline = self.store.codex_changes(self.home, None)
        waiting = self.store.codex_changes(self.home, baseline['cursors'])
        self.assertEqual(waiting['items'], [])
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('UPDATE thread_items SET completed_at_ms=2,item_json=?',
                       (json.dumps({'type': 'agentMessage', 'text': 'Complete', 'phase': 'final_answer'}),))
        db.close()
        finished = self.store.codex_changes(self.home, waiting['cursors'])
        self.assertEqual([m['text'] for m in finished['items']], ['Complete'])
        self.assertEqual(self.store.codex_changes(self.home, finished['cursors'])['items'], [])


    def test_selected_missing_thread_never_falls_back_to_another_chat(self):
        self.assertIsNone(self.store.select_thread([{'id': 'other'}], 'missing'))

    def test_codex_threads_support_updated_at_ms_schema(self):
        root = self.home / '.codex'
        root.mkdir()
        with sqlite3.connect(root / 'state_9.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at_ms INTEGER, '
                       'rollout_path TEXT, source TEXT, archived INTEGER)')
            db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?)', [
                ('older', 'Older', '/project', 1000, '', 'cli', 0),
                ('newer', 'Newer', '/project', 2000, '', 'cli', 0)])
        db.close()
        threads = self.store.local_threads('codex', self.home)
        self.assertEqual([t['id'] for t in threads], ['newer', 'older'])


    def test_museai_reads_only_selected_chat_without_sending(self):
        calls = []
        def cli(args):
            calls.append(args)
            if args == ['threads']:
                return [{'session_id': 'first', 'title': 'First'}, {'session_id': 'chosen', 'title': 'Chosen'}]
            return [{'role': 'user', 'text': 'Question'}, {'role': 'assistant', 'text': 'Answer'}]
        with mock.patch.object(self.store, 'cli_json', side_effect=cli):
            data = self.store.snapshot('museai', 'chosen')
        self.assertEqual(data['id'], 'chosen')
        self.assertEqual([m['text'] for m in data['messages']], ['Question', 'Answer'])
        self.assertEqual(calls, [['threads'], ['history', '--thread', 'chosen', '--limit', '500']])

    def test_codex_ms_recency_sorts_against_jsonl_mtime_in_seconds(self):
        root = self.home / '.codex'
        (root / 'sessions').mkdir(parents=True)
        with sqlite3.connect(root / 'state_9.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at_ms INTEGER, '
                       'rollout_path TEXT, source TEXT, archived INTEGER)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                       ('migrated', 'Migrated', '', 1000000, '', 'cli', 0))  # 1000 s
        db.close()
        rollout = root / 'sessions' / 'fresh.jsonl'
        rollout.write_text(json.dumps({'type': 'session_meta',
                                       'payload': {'id': 'fresh', 'source': 'cli'}}), encoding='utf-8')
        os.utime(rollout, (2000, 2000))  # newer, in seconds
        threads = self.store.local_threads('codex', self.home)
        self.assertEqual([t['id'] for t in threads], ['fresh', 'migrated'])

    def test_codex_thread_first_seen_after_baseline_is_baselined(self):
        root = self.home / '.codex'
        root.mkdir()
        with sqlite3.connect(root / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at INTEGER, '
                       'rollout_path TEXT, source TEXT, archived INTEGER)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)', ('main', 'Main', '', 1, '', 'cli', 0))
        db.close()
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('CREATE TABLE thread_items (thread_id TEXT, rollout_ordinal INTEGER, item_json TEXT)')
        db.close()
        baseline = self.store.codex_changes(self.home, None)
        with sqlite3.connect(root / 'state_5.sqlite') as db:
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)', ('late', 'Late', '', 2, '', 'cli', 0))
        db.close()
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('INSERT INTO thread_items VALUES (?,?,?)',
                       ('late', 1, json.dumps({'type': 'agentMessage', 'text': 'Old history'})))
        db.close()
        seen = self.store.codex_changes(self.home, baseline['cursors'])
        self.assertEqual(seen['items'], [])  # history baselined, not announced
        with sqlite3.connect(root / 'thread_history_1.sqlite') as db:
            db.execute('INSERT INTO thread_items VALUES (?,?,?)',
                       ('late', 2, json.dumps({'type': 'agentMessage', 'text': 'New answer'})))
        db.close()
        updates = self.store.codex_changes(self.home, seen['cursors'])
        self.assertEqual([item['text'] for item in updates['items']], ['New answer'])

    def test_freebuff_connect_never_falls_back_to_writable(self):
        spec = importlib.util.spec_from_file_location(
            'freebuff_store_test', HELPER.with_name('freebuffStore.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        missing = self.home / 'desktop-v2.db'
        with self.assertRaises(sqlite3.Error):
            module._connect(str(missing))
        self.assertFalse(missing.exists())  # a writable connect would create it


    def test_museai_cli_rejects_odd_payloads_and_skips_odd_entries(self):
        def run(stdout):
            return mock.Mock(returncode=0, stdout=stdout)
        with mock.patch.object(self.store.shutil, 'which', return_value='muse-cli'):
            with mock.patch.object(self.store.subprocess, 'run',
                                   return_value=run('[{"session_id": "a"}, "junk", 3]')):
                self.assertEqual(self.store.cli_json(['threads']), [{'session_id': 'a'}])
            for stdout in ('{"error": "nope"}', 'not json'):
                with mock.patch.object(self.store.subprocess, 'run', return_value=run(stdout)):
                    with self.assertRaises(RuntimeError):
                        self.store.cli_json(['threads'])
            with mock.patch.object(self.store.subprocess, 'run', side_effect=FileNotFoundError):
                with self.assertRaisesRegex(RuntimeError, 'not installed'):
                    self.store.cli_json(['threads'])


if __name__ == '__main__':
    unittest.main()
