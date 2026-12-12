"""Preparation imports must not turn generated Python caches into boot payloads."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare_cache_test', ROOT/'source/provision/prepare.py')
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class PreparationCacheTests(unittest.TestCase):
    def test_import_generated_cache_is_excluded_from_boot_overlay(self):
        with tempfile.TemporaryDirectory() as directory:
            source, target = Path(directory)/'overlay', Path(directory)/'root'
            library = source/'usr/local/lib'
            library.mkdir(parents=True)
            script = library/'phoenix_storage.py'
            script.write_text('VALUE = 42\n')
            # Match the installer: importing the storage source writes bytecode.
            with patch.object(sys, 'dont_write_bytecode', False):
                self.assertEqual(prepare.module('storage_cache_fixture', script).VALUE, 42)
            self.assertTrue(list((library/'__pycache__').glob('*.pyc')))
            (library/'legacy.pyc').write_bytes(b'old cache')
            (library/'legacy.pyo').write_bytes(b'old cache')
            prepare.copy_boot_overlay(source, target)
            self.assertEqual((target/'usr/local/lib/phoenix_storage.py').read_bytes(), script.read_bytes())
            self.assertFalse((target/'usr/local/lib/__pycache__').exists())
            self.assertFalse(list(target.rglob('*.pyc')))
            self.assertFalse(list(target.rglob('*.pyo')))


if __name__ == '__main__':
    unittest.main()
