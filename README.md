<img src="BigeyesHamster.png" width="160" alt="Hamster with big eyes">

# hampter

Quick & Dirty Persistent Function Output Memoizer. 
Stores function results on disk (in [LMDB](https://lmdb.readthedocs.io)), so slow calls run only once, even across application restarts and system restarts.

### Cache a function

```python
from src.hampter.hampter_lib import hampter

@hampter()
def add(a, b):
    return a + b

add(5, 3)  # runs
add(5, 3)  # result is cached from default hampter cache
```
### Features
- Named instances of Hampter for caching namespace/versioning ([`name='some_hampter_instance_name_here'`](#use-several-caches))
- Time To Live (TTL) on cached responses ([`ttl=60`](#expire-results))
- Rerun a function when its code changes (default), or keep its cached results ([`rerun_on_edit=False`](#rerun-after-editing-a-function))
- Keep results on disk across restarts (default), or only in memory until Python exits ([`persistent=False`](#forget-results-when-python-exits))

### Why?
In my machine learning tasks I have a lot of feature engineering functions that take a while to finish and I don't want to manage a seperate database/store.

# Considerations
Because this is Quick & Dirty:
- Results are stored with `pickle`, so only open cache files you trust.
- This is designed for single threaded applications.

### Feature List / Omri's TODO:[README.md](..%2F..%2FDownloads%2FREADME.md)
- Add package website so our README can have a cute hampter png :)

### Default hampter

`@hampter()` without a name uses the **default hampter**. With no setup, that is `hampter_default_cache.mdb`, stored in:

| OS | Default folder |
|---|---|
| Linux | `/var/tmp/hampter-<user id>` |
| macOS | `~/Library/Caches/hampter` |
| Windows | `%LOCALAPPDATA%\hampter` |

Use `initDefault` to change it:

```python
from src.hampter.hampter_lib import initDefault

# initDefault('hampter_default_cache')  # by default, it is as if you ran this line

initDefault('my_cache', '.')  # ./my_cache.mdb; without a folder, the default folder is used
```

### Expire results

```python
import time

@hampter(ttl=60)  # seconds
def current_time():
    return time.strftime('%H:%M:%S')
```

### Rerun after editing a function

By default, editing a cached function makes it run again. Use `rerun_on_edit=False` to keep its old results:

```python
@hampter(rerun_on_edit=False)
def price(x):
    return x * 2

price(10)  # runs: 20

# Now change the function to `return x * 3` and start the program again:
price(10)  # still cached: 20 (with rerun_on_edit=True it runs again: 30)
```

Or change it for a whole hampter instance (the decorator flag wins):

```python
from src.hampter.hampter_lib import setDefaultRerunOnEdit

setDefaultRerunOnEdit(False)            # the default hampter
setDefaultRerunOnEdit(False, 'random')  # a named one
```

Edits to other functions it calls are not noticed. For methods, the flag also covers the class variables and methods they use.

### Forget results when Python exits

By default, results are kept on disk. Use `persistent=False` to keep them only in memory, until the current Python process ends:

```python
@hampter(persistent=False)
def load(x):
    return x * 2

load(10)  # runs
load(10)  # cached

# Start the program again:
load(10)  # runs again (with persistent=True it is still cached)
```

Or for a whole hampter instance (the decorator flag wins):

```python
from src.hampter.hampter_lib import setDefaultPersistent

setDefaultPersistent(False)            # the default hampter
setDefaultPersistent(False, 'random')  # a named one
```

### Force a new result

```python
add(5, 3, hampter_force_generate=True)  # runs again and replaces the cached result
add(5, 3, True)                         # same thing
```

Rename the argument if you like:

```python
from src.hampter.hampter_lib import setForceGenerateVariableName

setForceGenerateVariableName('refresh')
add(5, 3, refresh=True)
```

### Cache methods

Instance variables are part of the cache key.

```python
class Car:
    def __init__(self, color):
        self.color = color

    @hampter()
    def describe(self):
        return f'{self.color} car'

Car('red').describe()   # runs
Car('red').describe()   # cached: same color
Car('blue').describe()  # runs
```

### Use several caches

```python
import random
from src.hampter.hampter_lib import init

init('random', '.')  # does not change the default hampter

@hampter('random')
def random_number(low, high):
    return random.randint(low, high)
```

### Clear a function's results

```python
random_number.clear()
```