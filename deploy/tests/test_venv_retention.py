import argparse
import fcntl
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'cleanup-venvs.py'


class RetentionTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('venv_retention', SOURCE)
        self.module = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.module)
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name).resolve()
        m = self.module
        m.APP = self.root / 'app'; m.APP.mkdir()
        m.VENVS = self.root / 'venvs'; m.VENVS.mkdir()
        m.LOCK = self.root / 'deploy.lock'; m.LOCK.touch()
        m.PROC = self.root / 'proc'; m.PROC.mkdir()
        self.process('1', 'systemd')
        self.versions = [str(i)*40 for i in range(1,7)]
        for sha in self.versions:
            folder = m.VENVS / sha; folder.mkdir()
            (folder/'pyvenv.cfg').write_text('home = /usr/bin')
            (folder/'package.txt').write_text('dependency')
        (m.APP/'.venv').symlink_to(m.VENVS/self.versions[0])
        (m.APP/'data').mkdir(); (m.APP/'data'/'lesson.pdf').write_text('student material')
        self.args = argparse.Namespace(apply=False,seed=self.versions[1:3],expect_active=self.versions[0],
                                       record=None,previous=None,lock_fd=None,scheduled=False)

    def tearDown(self): self.temp.cleanup()

    def process(self, pid, command, maps=''):
        folder=self.module.PROC/pid;folder.mkdir()
        (folder/'cmdline').write_bytes(command.encode())
        (folder/'maps').write_text(maps);(folder/'environ').write_bytes(b'')

    def test_preview_and_apply_keep_exactly_three_and_private_data(self):
        m=self.module
        self.assertEqual(len(m.run(self.args)),3)
        self.assertFalse((m.VENVS/'.successful.json').exists())
        self.assertTrue(all((m.VENVS/s).exists() for s in self.versions))
        self.args.apply=True;m.run(self.args)
        self.assertEqual({p.name for p in m.VENVS.iterdir() if p.is_dir()},set(self.versions[:3]))
        self.assertEqual((m.APP/'data'/'lesson.pdf').read_text(),'student material')

    def test_running_old_environment_is_preserved(self):
        m=self.module;old=self.versions[-1]
        self.process('55',str(m.APP/'.venv/bin/python'),str(m.VENVS/old/'lib/native.so'))
        self.args.apply=True;m.run(self.args)
        self.assertTrue((m.VENVS/old).exists())

    def test_symlink_entry_and_changed_active_fail_closed(self):
        m=self.module
        (m.VENVS/('a'*40)).symlink_to(m.APP/'data')
        self.args.apply=True
        with self.assertRaises(ValueError):m.run(self.args)
        self.assertTrue(all((m.VENVS/s).exists() for s in self.versions))
        (m.VENVS/('a'*40)).unlink();self.args.expect_active='b'*40
        with self.assertRaises(ValueError):m.run(self.args)

    def test_deploy_lock_prevents_concurrent_cleanup(self):
        with self.module.LOCK.open('a') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):self.module.run(self.args)

    def test_successful_record_keeps_two_predecessors(self):
        m=self.module;m.write_history(self.versions[1:])
        self.args.seed=[];self.args.record=self.versions[0];self.args.previous=self.versions[1];self.args.apply=True
        m.run(self.args)
        self.assertEqual({p.name for p in m.VENVS.iterdir() if p.is_dir()},set(self.versions[:3]))
        self.assertEqual(json.loads((m.VENVS/'.successful.json').read_text())['successful'][:3],self.versions[:3])

    def test_incomplete_history_never_prunes(self):
        self.args.seed=[];self.args.apply=True
        self.module.run(self.args)
        self.assertTrue(all((self.module.VENVS/s).exists() for s in self.versions))

    def test_empty_proc_refuses_pruning(self):
        import shutil
        shutil.rmtree(self.module.PROC/'1');self.args.apply=True
        with self.assertRaises(ValueError):self.module.run(self.args)
        self.assertTrue(all((self.module.VENVS/s).exists() for s in self.versions))

    def test_parent_deployment_lock_is_not_released(self):
        m=self.module
        with m.LOCK.open('a') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB);self.args.lock_fd=held.fileno()
            m.run(self.args)
            with m.LOCK.open('a') as other:
                with self.assertRaises(BlockingIOError):fcntl.flock(other,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_missing_history_after_failed_build_does_not_count_as_success(self):
        self.args.seed=[];self.args.record=self.versions[0];self.args.previous=self.versions[1];self.args.apply=True
        self.module.run(self.args)
        self.assertTrue((self.module.VENVS/self.versions[2]).exists())

    def test_unsafe_removal_implementation_refuses(self):
        self.args.apply=True
        with patch.object(self.module.shutil.rmtree,'avoids_symlink_attacks',False):
            with self.assertRaises(ValueError):self.module.run(self.args)
        self.assertTrue(all((self.module.VENVS/s).exists() for s in self.versions))
