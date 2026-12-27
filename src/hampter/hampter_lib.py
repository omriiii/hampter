import contextlib
import functools
import hashlib
import inspect
import keyword
import os
import pickle
import shlex
import stat
import struct
import subprocess
import sys
import threading
import time
import types
import warnings
import weakref
import zlib
from typing import get_type_hints

import lmdb

DEFAULT_NAME = 'hampter_default_cache'  # used when initDefault was never called
EXTENSION = '.mdb'  # what LMDB itself uses (data.mdb)

# Default db directory for the current OS, created when first used. Always private to the user: cache files are pickles,
# so whoever can write them can run code as you
if os.name == 'nt':
    DB_DIR = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~/AppData/Local'), 'hampter')
elif sys.platform == 'darwin':
    DB_DIR = os.path.expanduser('~/Library/Caches/hampter')
else:  # /var and /var/cache are only writable by root
    DB_DIR = f'/var/tmp/hampter-{os.getuid()}'

class CorruptedError(RuntimeError):
    """The cache file is damaged. Delete it to start with an empty cache."""

_LMDB_CORRUPTED = (lmdb.InvalidError, lmdb.VersionMismatchError, lmdb.CorruptedError, lmdb.PageNotFoundError,
                   lmdb.PageFullError, lmdb.PanicError)

def _corrupted(path, reason):
    files = [os.path.abspath(path), os.path.abspath(path) + '-lock']
    command = subprocess.list2cmdline(['del', *files]) if os.name == 'nt' else shlex.join(['rm', '-f', *files])
    return CorruptedError(f'hampter database {path} is corrupted ({reason}). To delete it and start with an empty cache, run:\n'
                          f'    {command}')

# Each entry is a checksum of everything after it (and the key), its creation time and the pickled result
_header = struct.Struct('<Id')  # checksum, creation time

def _pack(key, result):
    body = struct.pack('<d', time.time()) + pickle.dumps(result, 5)
    return struct.pack('<I', zlib.crc32(body, zlib.crc32(key))) + body

# Initialized hampter instances: name -> open LMDB environment
_instances = {}
_files = {}  # name -> os.stat of the opened file, to notice when it was deleted or replaced
_default = None  # name of the instance used by @hampter without a name, see initDefault
_init_lock = threading.RLock()
_rerun_on_edit = {}  # name -> bool, instances that are not in here use True
_persistent = {}  # same
_memory = {}  # name -> {key: entry}, the results that are not persistent
_force_name = 'hampter_force_generate'  # argument that makes a cached function run again, see setForceGenerateVariableName
_decorated = weakref.WeakSet()  # every cached function that still exists

def _make_db_dir():
    os.makedirs(DB_DIR, mode=0o700, exist_ok=True)
    if os.name != 'nt':  # /var/tmp is shared, so another user could have created the folder first
        info = os.lstat(DB_DIR)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError(f'hampter does not trust its default folder {DB_DIR}: it must be a real folder that you own and '
                                  'only you can write to. Fix or delete it, or pass another folder to hampter_lib.init(name, folder)')

def _open(path, map_size):
    if not os.path.isdir(os.path.dirname(path) or '.'):
        raise FileNotFoundError(f'hampter database folder does not exist: {os.path.dirname(path)}')
    try:
        # sync=False: fast writes that survive a program crash, but a power loss can corrupt the file
        env = lmdb.open(path, subdir=False, map_size=map_size, sync=False)
    except _LMDB_CORRUPTED as e:
        raise _corrupted(path, e) from e
    # Reading past the end of a truncated file would kill the process, so check the size first.
    # Get the size last: another process can be growing the file right now
    needed = (env.info()['last_pgno'] + 1) * env.stat()['psize']
    if os.path.getsize(path) < needed:
        env.close()
        raise _corrupted(path, 'file is truncated')
    return env

def _add(name, path, map_size):
    _instances[name] = _open(path, map_size)
    _files[name] = os.stat(path)

def init(name: str,  # the .mdb extension is optional
         db_fname_dir: str=None,  # existing folder, None = DB_DIR
         map_size: int=2**30):  # maximum db size in bytes
    if db_fname_dir is None:
        _make_db_dir()
        db_fname_dir = DB_DIR
    name = name.removesuffix(EXTENSION)
    path = os.path.join(db_fname_dir, name + EXTENSION)
    with _init_lock:
        if name in _instances:
            env = _instances[name]
            same_file = os.path.exists(path) and os.path.samestat(os.stat(path), _files[name])
            if same_file and env.info()['map_size'] == map_size:
                return  # already open, other threads may be using it
            _instances.pop(name).close()
        _add(name, path, map_size)

def initDefault(name: str=DEFAULT_NAME, db_fname_dir: str=None, map_size: int=2**30):
    """Like init, and also makes it the instance that @hampter uses when it is not given a name."""
    global _default
    with _init_lock:
        init(name, db_fname_dir, map_size)
        _default = name.removesuffix(EXTENSION)

def _check_force_name(func, name):
    if name in inspect.signature(func).parameters:
        raise TypeError(f"{func.__module__}.{func.__qualname__} has its own argument '{name}', so hampter cannot use that name to force "
                        "a new result; pick another one with hampter_lib.setForceGenerateVariableName(name)")

def setForceGenerateVariableName(name: str):
    """Rename the hampter_force_generate argument of every cached function, also the already decorated ones."""
    global _force_name
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        raise ValueError(f'the force generate argument needs a valid argument name, got {name!r}')
    for func in _decorated:
        _check_force_name(func, name)
    _force_name = name

def _used_name(name):  # None = the default instance
    return (name or _default or DEFAULT_NAME).removesuffix(EXTENSION)

def setDefaultRerunOnEdit(rerun_on_edit: bool, name: str=None):
    """Whether functions using this instance run again after their code changed, unless their decorator says otherwise."""
    _rerun_on_edit[_used_name(name)] = rerun_on_edit

def setDefaultPersistent(persistent: bool, name: str=None):
    """Whether results of functions using this instance outlive this Python process, unless their decorator says otherwise."""
    _persistent[_used_name(name)] = persistent

def _reopen():  # LMDB environments must not be shared with a forked child
    for name, env in list(_instances.items()):
        path, map_size = env.path(), env.info()['map_size']
        env.close()
        _add(name, path, map_size)

if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reopen)

@functools.lru_cache
def _code_id(code):
    consts = [_code_id(c) if isinstance(c, types.CodeType) else sorted(map(repr, c)) if isinstance(c, frozenset) else repr(c)
              for c in code.co_consts]
    return repr((code.co_code, code.co_names, consts))

def _identity(func, seen=(), with_code=True):
    """What makes a function itself: name, code, defaults and captured variables. Without code: only name and captured variables."""
    func = getattr(func, '_hampter_func', func)
    if not isinstance(func, types.FunctionType):
        return func
    if func in seen:  # recursive
        return func.__qualname__
    # A captured function with the same name is this function inside another decorator, so its code does not count either
    captured = [_identity(c.cell_contents, (*seen, func), with_code or getattr(c.cell_contents, '__qualname__', None) != func.__qualname__)
                for c in func.__closure__ or ()]
    name = f'{func.__module__}.{func.__qualname__}'
    return (f'{name}:{_code_id(func.__code__)}', func.__defaults__, func.__kwdefaults__, captured) if with_code else (name, captured)

@functools.lru_cache
def _names(code):
    """Every attribute and global name used by the code, including nested functions."""
    return code.co_names + tuple(n for c in code.co_consts if isinstance(c, types.CodeType) for n in _names(c))

def _class_state(func, cls):
    """The class variables and methods that func uses, directly or through other methods of cls."""
    state, todo, seen = {}, [func], set()
    while todo:
        f = todo.pop()
        f = getattr(f, '_hampter_func', f)
        if not isinstance(f, types.FunctionType) or f in seen:
            continue
        seen.add(f)
        todo += [c.cell_contents for c in f.__closure__ or ()]  # e.g. the method inside another decorator
        for name in _names(f.__code__):
            if name in state:
                continue
            state[name] = []
            for c in cls.__mro__:  # all of them, because super() can reach overridden ones
                if c.__module__ == 'builtins' or name not in vars(c):
                    continue
                value = vars(c)[name]
                if isinstance(value, (staticmethod, classmethod)):
                    value = value.__func__
                elif isinstance(value, property):
                    value = value.fget
                elif isinstance(value, functools.cached_property):
                    value = value.func
                elif isinstance(value, types.MemberDescriptorType):  # __slots__, already part of the instance
                    continue
                todo.append(value)
                state[name].append(pickle.dumps(_identity(value), 5))
    return repr([item for item in state.items() if item[1]]).encode()

def hampter(name: str=None,  # None = the default instance, looked up on every call
        ttl: float=-1,  # seconds a result stays valid, -1 = forever
        rerun_on_edit: bool=None,  # run again after the function's code changed, None = what the instance uses
        persistent: bool=None):  # False = keep results in memory, until Python exits, None = what the instance uses
    if callable(name):  # plain @hampter without parentheses
        return hampter()(name)
    if ttl != -1 and not ttl > 0:
        raise ValueError(f'ttl must be a positive number of seconds or -1, got {ttl}')

    def get_env():
        if name is None and _default is None:
            with _init_lock:
                if _default is None:  # another thread can have set it in the meantime
                    initDefault()
        used = _used_name(name)
        if used not in _instances:
            raise RuntimeError(f"hampter '{used}' is not initialized, call hampter_lib.init('{used}') first")
        return _instances[used]

    def is_persistent(used):
        return _persistent.get(used, True) if persistent is None else persistent

    def decorator(func):
        _check_force_name(func, _force_name)
        sig = inspect.signature(func)
        kinds = [p.kind for p in sig.parameters.values()]
        # f(a, b) can also be called as f(a, b, True) to force a new result, unless it takes *args
        force_index = None if inspect.Parameter.VAR_POSITIONAL in kinds else sum(k <= inspect.Parameter.POSITIONAL_OR_KEYWORD for k in kinds)
        simple = all(k == inspect.Parameter.POSITIONAL_OR_KEYWORD for k in kinds)
        prefix = hashlib.sha256(f'v3:{func.__module__}.{func.__qualname__}'.encode()).digest()[:8]
        identity = lambda with_code: hashlib.sha256(pickle.dumps(_identity(func, with_code=with_code), 5)).digest()
        is_method = func.__qualname__.rpartition('.')[0].rpartition('.')[2] not in ('', '<locals>')
        # Captured variables can change, so only functions without them have a fixed identity
        fixed_identity = None if getattr(func, '__closure__', None) else {b: identity(b) for b in (True, False)}

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            used = _used_name(name)
            env = get_env() if is_persistent(used) else None  # without one, no file is needed
            memory = _memory.setdefault(used, {})
            with_code = bool(_rerun_on_edit.get(used, True) if rerun_on_edit is None else rerun_on_edit)
            force_name = _force_name
            force = False  # not passed to func and not part of the key
            if force_name in kwargs:
                force = kwargs.pop(force_name)
            elif len(args) - 1 == force_index and isinstance(args[-1], bool):  # anything else is one argument too many
                *args, force = args
                args = tuple(args)
            if simple and not kwargs and len(args) == len(sig.parameters):
                call = args  # skip the slow bind when there is nothing to normalize
                first = args[:1]
            else:
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                first = bound.args[:1]
                call = (bound.args, sorted(bound.kwargs.items())) if bound.kwargs else bound.args
            try:
                digest = hashlib.sha256((fixed_identity[with_code] if fixed_identity else identity(with_code)) + pickle.dumps(call, 5))
                if with_code and is_method and first:  # the rest of the class counts as code too
                    cls = first[0] if isinstance(first[0], type) else type(first[0])
                    digest.update(_class_state(func, cls))
                key = prefix + digest.digest()[:16]
            except Exception as e:
                raise TypeError(f'hampter cannot build a cache key for {func.__qualname__}: {e}') from e

            try:
                with env.begin(buffers=True) if env else contextlib.nullcontext(memory) as store:
                    hit = None if force else store.get(key)
                    if hit is not None:
                        if len(hit) < _header.size or zlib.crc32(hit[4:], zlib.crc32(key)) != _header.unpack_from(hit)[0]:
                            raise _corrupted(env.path(), 'checksum mismatch')
                        if ttl == -1 or time.time() - _header.unpack_from(hit)[1] < ttl:
                            return pickle.loads(hit[_header.size:])
            except _LMDB_CORRUPTED as e:
                raise _corrupted(env.path(), e) from e

            print("Before execution")
            result = func(*args, **kwargs)
            print("After execution")
            try:
                entry = _pack(key, result)
            except Exception as e:
                warnings.warn(f'hampter cannot cache the result of {func.__qualname__}: {e}')
                return result
            if not env:
                memory[key] = entry
                return result
            try:
                with env.begin(write=True) as txn:
                    txn.put(key, entry)
            except lmdb.MapFullError:
                warnings.warn(f'hampter database {env.path()} is full, result not cached; pass a larger map_size to init')
            except _LMDB_CORRUPTED as e:
                raise _corrupted(env.path(), e) from e
            return result

        def clear():  # forget this function's results
            used = _used_name(name)
            memory = _memory.get(used, {})
            for key in list(memory):
                if key.startswith(prefix):
                    memory.pop(key, None)
            if not is_persistent(used) and used not in _instances:
                return
            with get_env().begin(write=True) as txn, txn.cursor() as cur:
                found = cur.set_range(prefix)
                while found and cur.key().startswith(prefix):
                    found = cur.delete()
        wrapper.clear = clear
        wrapper._hampter_func = func
        _decorated.add(wrapper)
        return wrapper
    return decorator
