import random
import tempfile
import time

from src.hampter import hampter_lib
from src.hampter.hampter_lib import init, initDefault, hampter

initDefault('test', tempfile.mkdtemp())

@hampter()
def add(a: int, b: int):
    time.sleep(5)
    return a + b

print(add(5, 3))
print(add(5, 3))  # cached: add() does not run again
print(add(5, 3, True))  # forced: runs again and replaces the cached result
print(add(5, 3, hampter_force_generate=True))  # same thing, by name

hampter_lib.setForceGenerateVariableName('refresh')  # use another name for it
print(add(5, 3, refresh=True))
try:
    hampter_lib.setForceGenerateVariableName('a')
except TypeError as e:
    print(e)  # add already has an argument called a

@hampter(ttl=1)  # results are valid for 1 second
def current_time():
    return time.strftime('%H:%M:%S')

print(current_time())
print(current_time())  # cached: same time as above
time.sleep(1.1)
print(current_time())  # expired: runs again

class Car:
    def __init__(self, color: str):
        self.color = color

    @hampter()  # the instance's variables are part of the cache key
    def getColor(self):
        return f'{self.color} car'

car = Car('red')
print(car.getColor())
print(car.getColor())          # cached
print(Car('red').getColor())   # cached: another car with same instance variables
print(Car('blue').getColor())  # different color: runs again
car.color = 'green'
print(car.getColor())          # color changed: runs again

init('random', tempfile.mkdtemp())  # a second hampter instance, with its own file

@hampter('random')
def random_number(low: int, high: int):
    return random.randint(low, high)

print(random_number(1, 1000))
print(random_number(1, 1000))  # cached: same number as above
print(random_number(1, 1000, refresh=True))  # forced: a new random number (we renamed hampter_force_generate to refresh above)
print(random_number(1, 1000))  # cached: the new number

# rerun_on_edit: defining a function again under the same name is the same as editing it
@hampter()
def greet(name: str):
    return f'Hello {name}'
print(greet('Omri'))

@hampter()
def greet(name: str):
    return f'Goodbye {name}'
print(greet('Omri'))  # edited: runs again

@hampter(rerun_on_edit=False)
def shout(name: str):
    return f'HELLO {name}'
print(shout('Omri'))

@hampter(rerun_on_edit=False)
def shout(name: str):
    return f'GOODBYE {name}'
print(shout('Omri'))  # edited, but still cached: HELLO

# persistent: False keeps results in memory, so they are gone the next time this script runs
@hampter(persistent=False)
def session_id():
    return random.randint(1, 1000)
print(session_id())
print(session_id())  # cached: same number as above

# Both can also be set for a whole hampter instance. A flag in the decorator wins
hampter_lib.setDefaultRerunOnEdit(False, 'random')
hampter_lib.setDefaultPersistent(False, 'random')
print(random_number(1, 1000))  # runs again: its earlier result is on disk, and now only memory is used
print(random_number(1, 1000))  # cached in memory

# ideas for later (maybe out of scope?)
# - mechanism to validate memoize db hasn't been tampered with
# - assurance for multi-writers?