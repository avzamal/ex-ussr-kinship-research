"""Private temporary sessions, no archive or network."""
import importlib.util
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'paid_archive.py'
spec = importlib.util.spec_from_file_location('paid_archive', SCRIPT)
pa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pa)


class PaidTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.session = self.root / 'session'
        self.image = self.root / 'example.jpg'
        self.image.write_bytes(b'example')
        self.run_at(0, 'init', '1970-01-01T00:00:00Z', '12', '--readers', 'A',
                    '--reserve', 'B', '--retain', '--buffer', '2')

    def run_at(self, t, *args):
        return pa.execute(self.session, args, clock=lambda: t)

    def save(self, t, key):
        return self.run_at(t, 'capture', key, str(self.image))

    def test_duplicates_late_and_bins(self):
        self.save(1, 'vol-1')
        self.save(2, 'vol-1')
        item = self.run_at(3, 'next', 'A')
        self.assertEqual(item['key'], 'vol-1')
        self.run_at(300, 'finish', 'A', 'vol-1', 'full', 'entry-2')
        self.save(605, 'vol-2')
        self.run_at(615, 'next', 'A')
        self.run_at(721, 'finish', 'A', 'vol-2', 'full', 'negative')
        r = self.run_at(780, 'report')
        self.assertEqual((r['captures'], r['acquired'], r['paid_read'], r['total_read']), (3, 2, 1, 2))
        self.assertEqual([x['acquired'] for x in r['bins']], [1, 0, 1])
        self.assertEqual([x['read'] for x in r['bins']], [0, 1, 0])
        self.assertEqual(r['bins'][-1]['acquired_per_min'], .5)
        self.assertEqual((r['per_paid_hour'], r['expiry_pct'], r['current_pct']), (5, 50, 100))
        with self.assertRaises(ValueError):
            self.save(722, 'vol-3')

    def test_reserve_and_recovery(self):
        for i in range(5):
            self.save(1+i, str(i))
        r = self.run_at(10, 'report')
        self.assertEqual(r['queues'], {'A': ['0', '1'], 'B': ['2', '3']})
        self.assertEqual(r['backlog'], ['4'])
        self.image.unlink()
        item = self.run_at(11, 'next', 'B')
        self.assertEqual(Path(item['file']).read_bytes(), b'example')
        self.assertEqual(self.run_at(12, 'next', 'B')['key'], item['key'])
        with self.assertRaises(ValueError):
            self.run_at(13, 'finish', 'A', '2', 'full', 'wrong')
        self.run_at(14, 'finish', 'B', '2', 'partial', 'edge')
        r = self.run_at(15, 'report')
        self.assertIn('2', r['unread'])
        self.assertIn('4', r['queues']['B'])
        self.assertEqual(r['total_read'], 0)
        self.run_at(16, 'release', 'B')
        self.assertEqual(self.run_at(17, 'report')['queues']['B'], [])

    def test_wait_and_unknown(self):
        self.assertIsNone(self.run_at(0, 'report')['current_pct'])
        self.run_at(10, 'next', 'A')
        self.run_at(15, 'next', 'A')
        self.assertEqual(self.run_at(16, 'report')['open_waits'], ['A'])
        self.save(40, '1')
        self.run_at(70, 'next', 'A')
        r = self.run_at(71, 'report')
        self.assertEqual(r['recorded_wait_seconds']['A'], 60)
        self.assertIsNone(r['recorded_wait_seconds']['B'])
        self.assertEqual(r['delivery_lag_seconds']['A'], 30)
        self.assertEqual(r['open_waits'], [])

    def test_concurrent_claim_and_restart(self):
        self.save(1, 'a')
        with ThreadPoolExecutor(2) as pool:
            got = list(pool.map(lambda _: self.run_at(10, 'next', 'A'), range(2)))
        self.assertEqual([g['key'] for g in got], ['a', 'a'])
        self.run_at(11, 'release', 'A')
        self.assertEqual(self.run_at(12, 'next', 'B')['key'], 'a')
        self.assertEqual(self.run_at(13, 'report')['acquired'], 1)

    def test_watch_and_recovery(self):
        inbox = self.session / 'incoming'
        inbox.mkdir(exist_ok=True)
        for name in ['42-7-125.jpg', '42-7-150.jpg', '42-8-100.jpg', '42-9-100.jpg.tmp']:
            import os
            (inbox / name).write_bytes(name.encode())
            os.utime(inbox / name, (5, 5))
        self.run_at(10, 'scan')
        self.run_at(12, 'scan')
        self.run_at(13, 'fail', '42-9', 'viewer offline')
        r = self.run_at(50, 'report')
        self.assertEqual((r['captures'], r['acquired'], r['bins'][0]['failures']), (3, 2, 1))
        self.assertEqual(r['bins'][0]['unread'], 2)
        self.assertTrue((self.session / 'latest.json').is_file())
        self.assertEqual(self.run_at(55, 'next', 'A')['key'], '42-7')
        self.run_at(56, 'finish', 'A', '42-7', 'partial', 'blur')
        self.run_at(57, 'retry', '42-7')
        self.assertEqual(self.run_at(58, 'report')['total_read'], 0)

    def test_expired_and_permissions(self):
        self.save(1, '1')
        self.run_at(2, 'next', 'A')
        with self.assertRaises(ValueError):
            self.run_at(303, 'finish', 'A', '1', 'full', 'late')
        self.assertEqual(self.run_at(304, 'next', 'B')['key'], '1')
        self.session = self.root / 'live'
        self.run_at(0, 'init', '1970-01-01T00:00:00Z', '1', '--readers', 'operator')
        with self.assertRaises(ValueError):
            self.save(10, 'test')
        self.run_at(12, 'seen', 'test')
        self.assertFalse((self.session / 'images').exists())
        self.assertIsNone(self.run_at(13, 'next', 'operator')['file'])
        self.run_at(14, 'finish', 'operator', 'test', 'full', 'none')
        self.assertEqual(self.run_at(60, 'report')['paid_read'], 1)

    def test_duplicate_verdict_and_missing_image(self):
        self.save(1, '1')
        item = self.run_at(2, 'next', 'A')
        Path(item['file']).unlink()
        self.assertEqual(self.run_at(3, 'report')['missing_unread'], ['1'])
        self.save(4, '1')
        self.run_at(5, 'finish', 'A', '1', 'full', 'verified')
        with self.assertRaises(ValueError):
            self.run_at(6, 'finish', 'A', '1', 'full', 'repeat')
        self.assertEqual(self.run_at(7, 'report')['paid_read'], 1)

    def test_expiry_and_stalled_reader(self):
        self.run_at(10, 'next', 'A')
        self.save(15, '1')
        r = self.run_at(320, 'report')
        self.assertIn('A', r['interrupted_waits'])
        self.assertIsNone(r['recorded_agent_minutes'])
        self.assertEqual(self.run_at(330, 'next', 'B')['key'], '1')
        self.run_at(340, 'finish', 'B', '1', 'full', 'ok')
        self.run_at(350, 'resume', 'A')
        self.run_at(360, 'next', 'A')
        self.run_at(370, 'release', 'A')
        self.assertEqual(self.run_at(720, 'report')['recorded_wait_seconds']['A'], 10)

    def test_attempts_and_alert(self):
        self.run_at(2, 'attempt', 'x')
        self.run_at(10, 'fail', 'x', 'offline')
        self.save(20, 'a')
        r = self.run_at(600, 'report')
        self.assertEqual(r['bins'][0]['attempts'], 1)
        self.assertTrue(r['alerts'])
        self.assertEqual(len(r['bins']), 2)

    def test_cap_and_midnight(self):
        with self.assertRaises(ValueError):
            pa.execute(self.root / 'bad', ['init', '2026-01-01T23:59:00+03:00', '60',
                       '--retain', '--readers'] + list('abcdefghijklmnop'))
        pa.execute(self.root / 'bad', ['init', '2026-01-01T23:59:00+03:00', '60',
                   '--retain', '--readers'] + list('abcdefghijklmno'))

    def test_final_poll_and_restart(self):
        import os
        for key, stamp in [('1', 719.5), ('2', 721)]:
            p = self.session / 'incoming' / ('42-' + key + '.jpg')
            p.write_bytes(b'final')
            os.utime(p, (stamp, stamp))
        result = self.run_at(722, 'watch')
        self.assertEqual((result['captures'], result['bins'][-1]['acquired']), (1, 1))
        self.assertEqual(self.run_at(800, 'scan')['acquired'], 1)

    def test_pull_last_pending_item(self):
        self.save(1, 'vol-1')
        self.assertEqual(self.run_at(2, 'next', 'B')['key'], 'vol-1')
        self.assertEqual(self.run_at(3, 'next', 'A'), {'empty': True})

    def test_resume_before_sweep(self):
        self.save(1, '1')
        self.run_at(2, 'next', 'A')
        self.run_at(302, 'resume', 'A')
        self.assertNotIn('A', self.run_at(303, 'report')['disabled'])

    def test_better_copy_and_reserve(self):
        self.save(1, 'a')
        first = self.run_at(2, 'next', 'B')
        self.image.write_bytes(b'better')
        self.save(3, 'a')
        self.assertEqual(self.run_at(4, 'next', 'B')['file'], first['file'])
        self.run_at(5, 'finish', 'B', 'a', 'partial', 'blur')
        self.run_at(6, 'retry', 'a')
        again = self.run_at(7, 'next', 'A')
        self.assertEqual(Path(again['file']).read_bytes(), b'better')
        self.assertIn('B', self.run_at(8, 'report')['reserve_used'])

    def test_stable_bin(self):
        self.save(1, 'a')
        self.run_at(2, 'next', 'A')
        self.run_at(300, 'finish', 'A', 'a', 'full', 'read')
        for t in (300, 301):
            self.assertEqual([x['read'] for x in self.run_at(t, 'report')['bins']], [0, 1])

    def test_committed_snapshot(self):
        from unittest.mock import patch
        import os
        import sqlite3
        f = self.session / 'incoming' / '42-7.jpg'
        f.write_bytes(b'frame')
        os.utime(f, (719, 719))
        original = Path.replace

        def interrupted(path, target):
            original(path, target)
            if target.name == 'latest.json':
                raise RuntimeError('interrupted after publication')

        with patch.object(Path, 'replace', interrupted), self.assertRaises(RuntimeError):
            self.run_at(720, 'watch')
        db = sqlite3.connect(str(self.session / 'archive.sqlite'))
        try:
            self.assertEqual(db.execute('SELECT count(*) FROM pages').fetchone()[0], 1)
        finally:
            db.close()
        self.assertEqual(self.run_at(725, 'watch')['captures'], 1)
