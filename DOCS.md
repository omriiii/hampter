

Docs to cover:
- All feature flags (ie each flag has its own topics discussed)
- Hampter Instance (is that the term we wanna lock in on?)
- Show what default no args hampter is equivilent to if we were to populate all arguments
- Considerations & Undocumented Behavior (multithread reads, function body pulling different values)


### Default hampter

`@hampter()` without a name uses the **default hampter**. With no setup, that is `hampter_default_cache.mdb`, stored in:

| OS | Default folder |
|---|---|
| Linux | `/var/tmp/hampter-<user id>` |
| macOS | `~/Library/Caches/hampter` |
| Windows | `%LOCALAPPDATA%\hampter` |

Use `initDefault` to change it:

```python
from hampter.hampter_lib import initDefault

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
from hampter.hampter_lib import setDefaultRerunOnEdit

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
from hampter.hampter_lib import setDefaultPersistent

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
from hampter.hampter_lib import setForceGenerateVariableName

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
from hampter.hampter_lib import init

init('random', '.')  # does not change the default hampter

@hampter('random')
def random_number(low, high):
    return random.randint(low, high)
```

### Clear a function's results

```python
random_number.clear()
```