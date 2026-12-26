"""Fail-closed, bounded O3DE Task 001 build candidate; never commits or pushes."""
from __future__ import annotations
import argparse, json, os, re, shutil, subprocess, sys, time
from pathlib import Path
PINNED_REPOSITORY = 'https://github.com/sifisonmasikane-byte/o3de.git'
PINNED_SHA = 'aa43dd94178570f8a944718d37ff797b5321247f'
MIN_FREE_GIB = 70
REQUIRED_FILES = ('TASK_QUEUE.md', 'CMakePresets.json', 'cmake/Platform/Linux/CMakePresets.json', 'Code/Framework/AzCore/CMakeLists.txt', 'Gems/Atom/RHI/Null/Code/CMakeLists.txt', 'Gems/Atom/RHI/Null/gem.json', 'scripts/run_o3de_llm_benchmark.py')
EXPECTED_TARGETS = ('AzCore', 'AzFramework', 'Gem.Atom_RHI_Null.Private', 'AzTestRunner', 'AzCore.Tests')

class GateError(RuntimeError):
    pass

def parse_version(text, pattern):
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        raise GateError(f'cannot parse version: {text[:160]!r}')
    return tuple((int(x) for x in match.group(1).split('.')))

def require_version(command, args, pattern, minimum):
    path = shutil.which(command)
    if not path:
        raise GateError(f'required tool absent: {command}')
    p = subprocess.run([path, *args], capture_output=True, text=True, timeout=15, check=False)
    text = (p.stdout + '\n' + p.stderr).strip()
    if p.returncode:
        raise GateError(f'{command} --version exit {p.returncode}: {text[:160]}')
    version = parse_version(text, pattern)
    if version < minimum:
        raise GateError(f'{command} {version} below required {minimum}')
    return text.splitlines()[0]

def target_names(ninja_output):
    names = set()
    for line in ninja_output.splitlines():
        name, sep, _ = line.partition(':')
        if sep and name.strip():
            names.add(name.strip())
    return names

def resolve_targets(available, expected=EXPECTED_TARGETS):
    missing = [x for x in expected if x not in available]
    if missing:
        raise GateError('configured Ninja graph lacks exact target(s): ' + ', '.join(missing))
    return list(expected)

def select_azcore_ctest_names(items):
    names = sorted({x.get('name') for x in items if isinstance(x, dict) and isinstance(x.get('name'), str) and (x['name'] == 'AzCore.Tests' or x['name'].startswith('AzCore.Tests.') or x['name'].startswith('AzCore.Tests/'))})
    if not names:
        raise GateError('CTest registered no AzCore.Tests suite; refusing empty test run')
    return names

def assert_ctest_passed(output, returncode):
    if returncode:
        raise GateError(f'CTest exited {returncode}')
    m = re.search('(\\d+)\\s+tests? failed out of\\s+(\\d+)', output, re.I)
    if not m:
        raise GateError('CTest summary missing; test count cannot be established')
    failed, total = map(int, m.groups())
    if total < 1:
        raise GateError('CTest reported zero tests; not a pass')
    if failed:
        raise GateError(f'CTest reports {failed} failed of {total}')
    return total

def check_source(source, expected_sha):
    if expected_sha != PINNED_SHA:
        raise GateError('requested SHA is not the reviewed immutable pin')
    if source.is_symlink() or not source.is_dir():
        raise GateError('source must be a real directory, not a symlink')

    def git(*args):
        return subprocess.run(['git', '-C', str(source), *args], capture_output=True, text=True, timeout=10, check=False)
    top, head, remote = (git('rev-parse', '--show-toplevel'), git('rev-parse', 'HEAD'), git('remote', 'get-url', 'origin'))
    if top.returncode or Path(top.stdout.strip()).resolve() != source.resolve():
        raise GateError('source is not Git checkout root')
    if head.returncode or head.stdout.strip() != expected_sha:
        raise GateError('source HEAD is not the immutable pin')
    if remote.returncode or remote.stdout.strip().rstrip('/') != PINNED_REPOSITORY:
        raise GateError('source origin is not the expected public fork')
    missing = [x for x in REQUIRED_FILES if not (source / x).is_file()]
    if missing:
        raise GateError('pinned source missing required input(s): ' + ', '.join(missing))
    queue = (source / 'TASK_QUEUE.md').read_text(encoding='utf-8')
    for marker in ('O3DE-TASK-001', 'AzCore', 'Atom', 'NullRenderer'):
        if marker not in queue:
            raise GateError(f'Task queue missing expected marker {marker!r}')
    return head.stdout.strip()

def disk_gib(path):
    return shutil.disk_usage(path).free / 1024 ** 3

def preflight(source, workspace, expected_sha):
    if workspace.is_symlink() or not workspace.is_dir():
        raise GateError('workspace must be a real directory')
    free = disk_gib(workspace)
    if free < MIN_FREE_GIB:
        raise GateError(f'only {free:.2f} GiB free; require {MIN_FREE_GIB} GiB before configure')
    sha = check_source(source, expected_sha)
    tools = {'cmake': require_version('cmake', ['--version'], 'cmake version\\s+(\\d+\\.\\d+(?:\\.\\d+)?)', (3, 28)), 'ninja': require_version('ninja', ['--version'], '(\\d+\\.\\d+(?:\\.\\d+)?)', (1, 10)), 'clang++': require_version('clang++', ['--version'], 'clang version\\s+(\\d+\\.\\d+(?:\\.\\d+)?)', (18, 0))}
    return {'source_sha': sha, 'free_gib': round(free, 2), 'tools': tools}

def write_overlay(source):
    overlay = source / 'CMakeUserPresets.json'
    if overlay.exists() or overlay.is_symlink():
        raise GateError('CMakeUserPresets.json already exists; refusing overwrite')
    data = {'version': 4, 'cmakeMinimumRequired': {'major': 3, 'minor': 28, 'patch': 0}, 'configurePresets': [{'name': 'linux-ninja-headless', 'displayName': 'Task 001 Linux Ninja headless candidate', 'description': 'Temporary local overlay; tests explicitly enabled; no display/GPU.', 'inherits': 'linux-ninja', 'binaryDir': '$env{O3DE_TASK001_BUILD_DIR}', 'cacheVariables': {'LY_3RDPARTY_PATH': '$env{O3DE_TASK001_THIRDPARTY_DIR}', 'CMAKE_C_COMPILER': 'clang', 'CMAKE_CXX_COMPILER': 'clang++', 'LY_DISABLE_TEST_MODULES': 'OFF', 'LY_MONOLITHIC_GAME': 'OFF', 'LY_UNITY_BUILD': 'ON'}}]}
    overlay.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return overlay

def run_stage(name, command, cwd, env, timeout, logs, stages):
    start = time.monotonic()
    logs.mkdir(parents=True, exist_ok=True)
    try:
        p = subprocess.run(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False)
        output = p.stdout or ''
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ''
        if isinstance(output, bytes):
            output = output.decode('utf-8', errors='replace')
        (logs / f'{name}.log').write_text(output, encoding='utf-8')
        stages[name] = {'status': 'TIMEOUT', 'seconds': round(time.monotonic() - start, 2), 'timeout_seconds': timeout}
        raise GateError(f'{name} exceeded {timeout}s timeout') from exc
    (logs / f'{name}.log').write_text(output, encoding='utf-8')
    stages[name] = {'status': 'PASS' if p.returncode == 0 else 'FAIL', 'seconds': round(time.monotonic() - start, 2), 'exit_code': p.returncode}
    if p.returncode:
        raise GateError(f"{name} exited {p.returncode}; log: {logs / (name + '.log')}")
    return output
import tempfile
import unittest
import subprocess
import sys
import io
import importlib.util
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
import test_task001_build as c

class CandidateGuardTests(unittest.TestCase):

    def test_requires_exact_targets_no_fallback(self):
        actual = {'AzCore', 'AzFramework', 'Gem.Atom_RHI_Null.Private', 'AzTestRunner', 'AzCore.Tests'}
        self.assertEqual(c.resolve_targets(actual), list(c.EXPECTED_TARGETS))
        with self.assertRaises(c.GateError):
            c.resolve_targets(actual - {'AzCore.Tests'})

    def test_ninja_inventory_parses_target_names_only(self):
        self.assertEqual(c.target_names('AzCore: phony\nfoo.cc.o: CXX_COMPILER\n'), {'AzCore', 'foo.cc.o'})

    def test_only_azcore_test_suite_selected(self):
        found = c.select_azcore_ctest_names([{'name': 'AzCore.Tests'}, {'name': 'AzCore.Tests.sandbox'}, {'name': 'AzFramework.Tests'}, {'name': 'SomeAzCore.Tests.extra'}])
        self.assertEqual(found, ['AzCore.Tests', 'AzCore.Tests.sandbox'])
        with self.assertRaises(c.GateError):
            c.select_azcore_ctest_names([{'name': 'AzFramework.Tests'}])

    def test_zero_ctest_is_not_success(self):
        with self.assertRaises(c.GateError):
            c.assert_ctest_passed('100% tests passed, 0 tests failed out of 0', 0)

    def test_failed_ctest_is_not_success(self):
        with self.assertRaises(c.GateError):
            c.assert_ctest_passed('50% tests passed, 1 tests failed out of 2', 0)

    def test_nonzero_ctest_count_required(self):
        self.assertEqual(c.assert_ctest_passed('100% tests passed, 0 tests failed out of 7', 0), 7)

    def test_wrong_source_pin_fails_before_git_or_downloads(self):
        with self.assertRaisesRegex(c.GateError, 'immutable pin'):
            c.check_source(Path('/no/source'), '0' * 40)

    def test_disk_gate_fails_closed_before_source_access(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(c, 'disk_gib', return_value=69.99):
                with self.assertRaisesRegex(c.GateError, '70 GiB'):
                    c.preflight(Path(td) / 'missing', Path(td), c.PINNED_SHA)

    def test_preset_never_overwrites_existing_user_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'CMakeUserPresets.json'
            p.write_text('keep', encoding='utf-8')
            with self.assertRaisesRegex(c.GateError, 'refusing overwrite'):
                c.write_overlay(Path(td))
            self.assertEqual(p.read_text(encoding='utf-8'), 'keep')
    def test_cli_exception_annotation_redacts_details(self):
        runner = Path(__file__).with_name('task001_build.py')
        spec = importlib.util.spec_from_file_location('candidate_runner', runner)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        captured = io.StringIO()
        with redirect_stderr(captured):
            code = module.report_cli_exception(RuntimeError('SECRET_SENTINEL'))
        self.assertEqual(code, 2)
        self.assertIn('::error title=Task001 runner startup::', captured.getvalue())
        self.assertIn('UnexpectedError', captured.getvalue())
        self.assertNotIn('SECRET_SENTINEL', captured.getvalue())

    def test_cli_subcommands_construct_with_pinned_sha(self):
        runner = Path(__file__).with_name('task001_build.py')
        for subcommand in ('preflight', 'build'):
            with self.subTest(subcommand=subcommand):
                proc = subprocess.run([sys.executable, str(runner), subcommand, '--help'],
                    capture_output=True, text=True, timeout=10, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('--expected-sha', proc.stdout)
                self.assertNotIn('NameError', proc.stderr)

if __name__ == '__main__':
    unittest.main(verbosity=2)
