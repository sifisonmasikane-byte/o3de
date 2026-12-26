"""Fail-closed, stdlib-only queue state management for the O3DE candidate.

This module manages queue metadata only. It never executes task definitions. A
worker must call complete_task only after independently confirming task success;
otherwise it should release_claim so the queue head can be retried safely.
"""
from __future__ import annotations
import copy
import fcntl
import json
import os
import secrets
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
STATE_FILENAME = 'STATE.json'
LOCK_FILENAME = '.STATE.json.lock'
CLAIM_FIELD = '_queue_claim'
RECEIPTS_FIELD = '_queue_receipts'

class QueueError(RuntimeError):
    pass

class StateError(QueueError):
    pass

class ClaimError(QueueError):
    pass

def _root_path(root: os.PathLike[str] | str) -> Path:
    try:
        resolved = Path(root).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise StateError(f'queue root is unavailable: {root}') from exc
    if not resolved.is_dir():
        raise StateError('queue root must be a directory')
    return resolved

@contextmanager
def _locked_root(root: os.PathLike[str] | str) -> Iterator[Path]:
    directory = _root_path(root)
    lock_path = directory / LOCK_FILENAME
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(lock_path, flags, 384)
    except OSError as exc:
        raise StateError('cannot safely open queue lock file') from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StateError('queue lock path is not a regular file')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise StateError(f'duplicate JSON key: {key}')
        obj[key] = value
    return obj

def _read_unlocked(directory: Path) -> dict[str, Any]:
    path = directory / STATE_FILENAME
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise StateError('cannot safely open STATE.json') from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StateError('STATE.json is not a regular file')
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            fd = -1
            try:
                state = json.load(stream, object_pairs_hook=_no_duplicate_keys)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise StateError('STATE.json is invalid JSON or UTF-8') from exc
    finally:
        if fd >= 0:
            os.close(fd)
    _validate_state(state)
    return state

def _is_task_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and (value == value.strip())

def _validate_state(state: Any) -> None:
    if not isinstance(state, dict):
        raise StateError('STATE.json root must be an object')
    for key in ('active_task', 'queued_tasks', 'completed_tasks'):
        if key not in state:
            raise StateError(f'STATE.json is missing {key}')
    queued = state['queued_tasks']
    completed = state['completed_tasks']
    if not isinstance(queued, list) or not all((_is_task_id(task) for task in queued)):
        raise StateError('queued_tasks must be an ordered list of non-empty task IDs')
    if not isinstance(completed, list) or not all((_is_task_id(task) for task in completed)):
        raise StateError('completed_tasks must be an ordered list of non-empty task IDs')
    if len(set(queued)) != len(queued):
        raise StateError('queued_tasks contains duplicate task IDs')
    if len(set(completed)) != len(completed):
        raise StateError('completed_tasks contains duplicate task IDs')
    if set(queued).intersection(completed):
        raise StateError('a task cannot be both queued and completed')
    active = state['active_task']
    expected_active = queued[0] if queued else None
    if active != expected_active:
        raise StateError('active_task must be the queue head, or null when empty')
    claim = state.get(CLAIM_FIELD)
    if claim is not None:
        if not isinstance(claim, dict) or set(claim) != {'task_id', 'worker_id', 'claim_id'} or (not _is_task_id(claim.get('task_id'))) or (not _is_task_id(claim.get('worker_id'))) or (not isinstance(claim.get('claim_id'), str)) or (len(claim['claim_id']) < 32) or (claim['task_id'] != expected_active):
            raise StateError('active queue claim is malformed or not for the queue head')
    receipts = state.get(RECEIPTS_FIELD, [])
    if not isinstance(receipts, list):
        raise StateError('queue receipts must be a list')
    seen_tokens: set[str] = set()
    for receipt in receipts:
        if not isinstance(receipt, dict) or set(receipt) != {'task_id', 'claim_id', 'outcome'} or (not _is_task_id(receipt.get('task_id'))) or (not isinstance(receipt.get('claim_id'), str)) or (len(receipt['claim_id']) < 32) or (receipt.get('outcome') not in {'completed', 'released'}):
            raise StateError('queue receipt is malformed')
        token = receipt['claim_id']
        if token in seen_tokens:
            raise StateError('queue receipts contain a duplicate claim token')
        seen_tokens.add(token)
        if receipt['outcome'] == 'completed' and receipt['task_id'] not in completed:
            raise StateError('completed receipt does not match completed_tasks')
        if claim is not None and token == claim['claim_id']:
            raise StateError('active claim token already has a final receipt')

def read_state(root: os.PathLike[str] | str) -> dict[str, Any]:
    with _locked_root(root) as directory:
        return copy.deepcopy(_read_unlocked(directory))

def _atomic_write(directory: Path, state: dict[str, Any]) -> None:
    payload = (json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    fd, temp_name = tempfile.mkstemp(prefix=f'.{STATE_FILENAME}.', suffix='.tmp', dir=directory)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 384)
        with os.fdopen(fd, 'wb') as stream:
            fd = -1
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, directory / STATE_FILENAME)
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise

def update_state(root: os.PathLike[str] | str, mutator: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any]:
    if not callable(mutator):
        raise TypeError('mutator must be callable')
    with _locked_root(root) as directory:
        current = _read_unlocked(directory)
        candidate = copy.deepcopy(current)
        replacement = mutator(candidate)
        if replacement is not None:
            if not isinstance(replacement, dict):
                raise StateError('mutator must return a dictionary or None')
            candidate = replacement
        candidate = copy.deepcopy(candidate)
        protected = ('active_task', 'queued_tasks', 'completed_tasks', CLAIM_FIELD, RECEIPTS_FIELD)
        if any((candidate.get(key) != current.get(key) for key in protected)):
            raise StateError('queue control fields may only change through claim/complete/release APIs')
        _validate_state(candidate)
        _atomic_write(directory, candidate)
        return copy.deepcopy(candidate)

def _validate_worker_id(worker_id: Any) -> None:
    if not _is_task_id(worker_id):
        raise ClaimError('worker_id must be a non-empty trimmed string')

def claim_next(root: os.PathLike[str] | str, worker_id: str) -> dict[str, str] | None:
    _validate_worker_id(worker_id)
    with _locked_root(root) as directory:
        state = _read_unlocked(directory)
        if not state['queued_tasks']:
            return None
        if state.get(CLAIM_FIELD) is not None:
            raise ClaimError('queue head already has an active claim')
        task_id = state['queued_tasks'][0]
        claim = {'task_id': task_id, 'worker_id': worker_id, 'claim_id': secrets.token_urlsafe(32)}
        state[CLAIM_FIELD] = claim
        _validate_state(state)
        _atomic_write(directory, state)
        return copy.deepcopy(claim)

def _receipt_for(state: dict[str, Any], claim_id: str) -> dict[str, Any] | None:
    for receipt in state.get(RECEIPTS_FIELD, []):
        if receipt['claim_id'] == claim_id:
            return receipt
    return None

def _validate_operation_ids(task_id: Any, claim_id: Any) -> None:
    if not _is_task_id(task_id):
        raise ClaimError('task_id must be a non-empty trimmed string')
    if not isinstance(claim_id, str) or len(claim_id) < 32:
        raise ClaimError('claim_id is malformed')

def complete_task(root: os.PathLike[str] | str, task_id: str, claim_id: str) -> dict[str, Any]:
    _validate_operation_ids(task_id, claim_id)
    if task_id.startswith('O3DE-TASK-'):
        raise ClaimError(
            'completion of O3DE task IDs is disabled until an independently reviewed acceptance validator is implemented'
        )
    with _locked_root(root) as directory:
        state = _read_unlocked(directory)
        receipt = _receipt_for(state, claim_id)
        if receipt is not None:
            if receipt['task_id'] == task_id and receipt['outcome'] == 'completed':
                return copy.deepcopy(state)
            raise ClaimError('claim token has already been finalized differently')
        claim = state.get(CLAIM_FIELD)
        if not claim or claim['task_id'] != task_id or (not secrets.compare_digest(claim['claim_id'], claim_id)):
            raise ClaimError('completion requires the matching active claim')
        if not state['queued_tasks'] or state['queued_tasks'][0] != task_id:
            raise StateError('claimed task is not the queue head')
        state['queued_tasks'] = state['queued_tasks'][1:]
        state['completed_tasks'].append(task_id)
        state['active_task'] = state['queued_tasks'][0] if state['queued_tasks'] else None
        state.pop(CLAIM_FIELD, None)
        state.setdefault(RECEIPTS_FIELD, []).append({'task_id': task_id, 'claim_id': claim_id, 'outcome': 'completed'})
        _validate_state(state)
        _atomic_write(directory, state)
        return copy.deepcopy(state)

def release_claim(root: os.PathLike[str] | str, task_id: str, claim_id: str) -> dict[str, Any]:
    _validate_operation_ids(task_id, claim_id)
    with _locked_root(root) as directory:
        state = _read_unlocked(directory)
        receipt = _receipt_for(state, claim_id)
        if receipt is not None:
            if receipt['task_id'] == task_id and receipt['outcome'] == 'released':
                return copy.deepcopy(state)
            raise ClaimError('claim token has already been finalized differently')
        claim = state.get(CLAIM_FIELD)
        if not claim or claim['task_id'] != task_id or (not secrets.compare_digest(claim['claim_id'], claim_id)):
            raise ClaimError('release requires the matching active claim')
        state.pop(CLAIM_FIELD, None)
        state.setdefault(RECEIPTS_FIELD, []).append({'task_id': task_id, 'claim_id': claim_id, 'outcome': 'released'})
        _validate_state(state)
        _atomic_write(directory, state)
        return copy.deepcopy(state)
