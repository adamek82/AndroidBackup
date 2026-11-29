import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import backup


class RemoteFailureTests(unittest.TestCase):
    def test_missing(self):
        path = '/sdcard/Android/media/example/.nomedia'
        msg = f'dd: {path}: No such file or directory\r\n0+0 records in\r\n0 bytes (0 B) copied\r\n'
        self.assertEqual(backup.classify_remote_failure(msg, path), 'REMOTE_FILE_MISSING')

    def test_other_failures(self):
        for message in ('Input/output error', 'Permission denied', 'Not a directory'):
            self.assertEqual(backup.classify_remote_failure(f'dd: /sdcard/a: {message}', '/sdcard/a'), 'REMOTE_READ_ERROR')
        self.assertEqual(backup.classify_remote_failure('dd: /sdcard/b: No such file or directory', '/sdcard/a'), 'REMOTE_READ_ERROR')
        self.assertEqual(backup.classify_remote_failure('dd: /sdcard/a: No such file or directory\ndd: Input/output error', '/sdcard/a'), 'REMOTE_READ_ERROR')

    def test_partial_hash_not_accepted(self):
        self.assertEqual(backup.parse_digest(1, '114688 bytes copied\n' + 'a'*64 + '  -'), (None, None))

    def test_empty_hash(self):
        digest = hashlib.sha256(b'').hexdigest()
        self.assertEqual(backup.parse_digest(0, '0 bytes (0 B) copied\n' + digest + '  -'), (0, digest))


class InventoryTests(unittest.TestCase):
    def test_changes(self):
        e = backup.Entry
        old = [e('/sdcard/a', 'a', 1, 2, False), e('/sdcard/b', 'b', 1, 2, False), e('/sdcard/d', 'd', 1, 2, True)]
        new = [e('/sdcard/a', 'a', 1, 3, False), e('/sdcard/c', 'c', 3, 4, False), e('/sdcard/d', 'd', 9, 9, True)]
        result = backup.inventory_changes(old, new)
        self.assertEqual([x['path'] for x in result['added']], ['/sdcard/c'])
        self.assertEqual([x['path'] for x in result['removed']], ['/sdcard/b'])
        self.assertEqual(result['modified'][0]['before']['mtime'], 2)
        self.assertEqual(result['modified'][0]['after']['mtime'], 3)
        self.assertEqual(len(result['modified']), 1)

    def test_order_does_not_matter(self):
        e = backup.Entry('/sdcard/a', 'a', 1, 2, False)
        f = backup.Entry('/sdcard/b', 'b', 1, 2, False)
        self.assertFalse(any(backup.inventory_changes([e, f], [f, e]).values()))


class VerificationTests(unittest.TestCase):
    def run_case(self, missing=False, drift=False, fatal=False, sample=False, read_error=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'a'
            path.write_bytes(b'abc')
            entry = backup.Entry('/sdcard/a', 'a', 3, int(path.stat().st_mtime), False)
            digest = hashlib.sha256(b'abc').hexdigest()
            record = (0, f'3 bytes copied\n{digest}  -')
            if missing:
                record = (1, 'dd: /sdcard/a: No such file or directory\r\n0 bytes copied')
            elif read_error:
                record = (1, 'dd: /sdcard/a: Input/output error\r\n0 bytes copied')
            after = [] if drift else [entry]
            with patch.object(backup, '__file__', str(root / 'backup.py')), patch.object(backup, 'probe_verifier'), patch.object(backup, 'checked_batch', return_value=[record]), patch.object(backup, 'manifest', return_value=after, side_effect=RuntimeError('scan failed') if fatal else None):
                if fatal:
                    with self.assertRaisesRegex(RuntimeError, 'scan failed'):
                        backup.verify_only([], {}, root, [entry])
                elif missing or drift or read_error:
                    with self.assertRaises(SystemExit) as exc:
                        backup.verify_only([], {}, root, [entry], only_path='a' if sample else None)
                    self.assertEqual(exc.exception.code, 2)
                else:
                    backup.verify_only([], {}, root, [entry], only_path='a' if sample else None)
            report = json.loads(next(root.glob('verify-*.jsonl')).read_text())
            summary = json.loads(next(root.glob('verify-*.summary.json')).read_text())
            self.assertEqual(path.read_bytes(), b'abc')
            return report, summary

    def test_disappearing_file(self):
        row, result = self.run_case(missing=True, drift=True)
        self.assertEqual(row['issues'], ['REMOTE_FILE_MISSING'])
        self.assertFalse(result['complete'])
        self.assertFalse(result['inventory_stable'])
        self.assertIsNone(result['fatal'])
        self.assertEqual(result['inventory_changes']['removed'][0]['path'], '/sdcard/a')
        self.assertEqual(result['counts']['FILES_WITH_ERRORS'], 1)

    def test_drift_without_file_errors(self):
        row, result = self.run_case(drift=True)
        self.assertEqual(row['status'], 'VERIFIED')
        self.assertFalse(result['complete'])
        self.assertIsNone(result['fatal'])

    def test_stable(self):
        _, result = self.run_case()
        self.assertTrue(result['complete'])
        self.assertTrue(result['inventory_stable'])

    def test_read_error(self):
        row, result = self.run_case(read_error=True)
        self.assertEqual(row['issues'], ['REMOTE_READ_ERROR'])
        self.assertTrue(result['complete'])

    def test_sample(self):
        _, result = self.run_case(sample=True)
        self.assertTrue(result['complete'])
        self.assertIsNone(result['inventory_stable'])
        self.assertEqual(result['scope'], 'sample')

    def test_fatal_scan(self):
        _, result = self.run_case(fatal=True)
        self.assertFalse(result['complete'])
        self.assertEqual(result['fatal'], 'scan failed')
        self.assertIsNone(result['inventory_stable'])


if __name__ == '__main__':
    unittest.main()
