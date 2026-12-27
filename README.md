<img src="BigeyesHamster.png" width="160" alt="Hamster with big eyes">

# hampter

Quick & Dirty Persistent Function Output Memoizer. 
Stores function results on disk (in [LMDB](https://lmdb.readthedocs.io)), so slow calls run only once, even across restarts and processes.

### Why?
In my machine learning tasks I have a lot of feature engineering functions that take a while to finish and I don't want to manage a seperate database/store.


### Cache a function

```python
from src.hampter.hampter_lib import hampter

@hampter()
def add(a, b):
    return a + b

add(5, 3)  # runs
add(5, 3)  # cached
```

### Default hampter

`@hampter()` without a name uses the **default hampter**. With no setup, that is `hampter_default_cache.mdb`, stored in:

| OS | Default folder |
|---|---|
| Linux | `/var/tmp/hampter-<user id>` |
| macOS | `~/Library/Caches/hampter` |
| Windows | `%LOCALAPPDATA%\hampter` |

Use `init_default` to change it:

```python
from src.hampter.hampter_lib import init_default

# init_default('hampter_default_cache')  # by default, it is as if you ran this line

init_default('my_cache', '.')  # ./my_cache.mdb; without a folder, the default folder is used
```

### Expire results

```python
import time

@hampter(ttl=60)  # seconds
def current_time():
    return time.strftime('%H:%M:%S')
```

### Force a new result

```python
add(5, 3, hampter_force_generate=True)  # runs again and replaces the cached result
add(5, 3, True)                         # same thing
```

Rename the argument if you like:

```python
from src.hampter.hampter_lib import set_force_generate_name

set_force_generate_name('refresh')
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

# Considerations
Because this is Quick & Dirty:
- Results are stored with `pickle`, so only open cache files you trust.
- This is designed for single threaded applications.

### Feature List / Omri's TODO:
- I haven't considered what happens if someone writes a function, caches it, and then edits the function.
- Functionality for cache per application runtime that terminates when application closes
- Add package website so our README can have a cute hampter png :)