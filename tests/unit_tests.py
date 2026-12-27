"""Run with: python -m unittest -v unit_tests"""
import contextlib
import functools
import gc
import io
import math
import multiprocessing
import os
import random
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from unittest import mock

import lmdb

from src.hampter import hampter_lib

HERE = os.path.dirname(os.path.abspath(__file__))


def value(i):
    return f'value-{i}-' * 5


class HampterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, 'db.mdb')
        self.out = io.StringIO()  # collects the "Before/After execution" prints
        out = contextlib.redirect_stdout(self.out)
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.addCleanup(self.close)
        hampter_lib.initDefault('db', self.dir)

    def close(self):
        for name in list(hampter_lib._instances):
            hampter_lib._instances.pop(name).close()
        hampter_lib._default = None
        hampter_lib._rerun_on_edit.clear()
        hampter_lib._persistent.clear()
        hampter_lib._memory.clear()  # like a new process

    def runs(self):
        """How many times a cached function really ran."""
        return self.out.getvalue().count('Before execution')


class TestCorruption(HampterTest):
    def fill(self, n=500):
        cached = hampter_lib.hampter('db')(value)
        for i in range(n):
            cached(i)
        self.close()
        with open(self.path, 'rb') as f:
            return bytearray(f.read())

    def write(self, data):
        self.close()
        with open(self.path, 'wb') as f:
            f.write(data)

    def assert_init_fails(self):
        with self.assertRaises(hampter_lib.CorruptedError) as e:
            hampter_lib.init('db', self.dir)
        self.assertIn(self.path, str(e.exception))
        self.assertIn('To delete it', str(e.exception))
        return str(e.exception)

    def test_garbage_file(self):
        self.write(random.Random(0).randbytes(50_000))
        self.assert_init_fails()

    def test_other_file_types(self):
        self.write(b'just some text')
        self.assert_init_fails()
        os.remove(self.path)
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE t(x)')
        self.assert_init_fails()

    def test_damaged_header(self):
        data = self.fill()
        data[:8192] = bytes(8192)
        self.write(data)
        self.assert_init_fails()

    def test_truncated_file(self):  # without the size check this kills the whole process
        data = self.fill()
        for size in (8192, len(data) // 2, len(data) - 4096):
            with self.subTest(size=size):
                self.write(data[:size])
                self.assert_init_fails()

    def test_damaged_result_raises(self):
        data = self.fill()
        text = value(123).encode()
        self.assertIn(text, data)
        # Still a valid pickle, just with the wrong text. Every copy, because LMDB can leave old ones in unused pages
        self.write(data.replace(text, b'V' + text[1:]))
        hampter_lib.init('db', self.dir)
        cached = hampter_lib.hampter('db')(value)
        with self.assertRaisesRegex(hampter_lib.CorruptedError, 'checksum'):
            cached(123)
        self.assertEqual(cached(124), value(124))  # undamaged entries still work

    def test_random_damage_never_returns_a_wrong_result(self):
        # In a subprocess: badly damaged page links can crash LMDB itself, which is loud but would end the test run
        original = self.fill()
        code = ('import hampter_lib, sys, unit_tests as t\n'
                'hampter_lib.init("db", sys.argv[1]); f = hampter_lib.hampter("db")(t.value)\n'
                'for i in range(500):\n'
                '    try: assert f(i) == t.value(i), "WRONG RESULT"\n'
                '    except hampter_lib.CorruptedError: print("DETECTED")\n')
        rnd, detected = random.Random(0), 0
        for trial in range(10):
            data = bytearray(original)
            for _ in range(20):
                data[rnd.randrange(8192, len(data))] ^= 1 << rnd.randrange(8)
            self.write(data)
            p = subprocess.run([sys.executable, '-c', code, self.dir], cwd=HERE, capture_output=True, text=True)
            self.assertNotIn('WRONG RESULT', p.stderr)
            detected += 'DETECTED' in p.stdout
        self.assertGreater(detected, 5)

    @unittest.skipIf(os.name == 'nt', 'runs a POSIX shell command')
    def test_command_in_the_error_deletes_the_cache(self):
        folder = os.path.join(self.dir, "it's a folder; with $odd names")
        os.mkdir(folder)
        self.path = os.path.join(folder, 'db.mdb')
        self.write(b'garbage' * 1000)
        open(self.path + '-lock', 'w').close()
        bystander = os.path.join(folder, 'db2')
        open(bystander, 'w').close()
        with self.assertRaises(hampter_lib.CorruptedError) as e:
            hampter_lib.init('db', folder)
        command = str(e.exception).splitlines()[-1].strip()
        subprocess.run(command, shell=True, check=True)
        self.assertEqual(os.listdir(folder), ['db2'])
        hampter_lib.init('db', folder)
        self.assertEqual(hampter_lib.hampter('db')(value)(1), value(1))


class TestOpeningTwice(HampterTest):
    def test_same_instance_twice(self):
        before = hampter_lib.hampter('db')(value)
        before(1)
        hampter_lib.init('db', self.dir)
        before(1), hampter_lib.hampter('db')(value)(1)
        self.assertEqual(self.runs(), 1)  # nothing lost, and old decorators still work

    def test_again_while_threads_are_using_it(self):
        cached, results = hampter_lib.hampter('db')(value), []
        def work():
            try:
                results.append(all(cached(i % 500) == value(i % 500) for i in range(5000)))
            except Exception as e:
                results.append(e)
        threads = [threading.Thread(target=work) for _ in range(4)]
        [t.start() for t in threads]
        while any(t.is_alive() for t in threads):
            hampter_lib.init('db', self.dir)
        self.assertEqual(results, [True] * 4)

    def test_first_opened_by_many_threads_at_once(self):
        errors, barrier = [], threading.Barrier(8)
        def work():
            barrier.wait()
            try:
                hampter_lib.init('new', self.dir)
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(errors, [])

    def test_same_name_in_another_folder_switches_to_it(self):
        cached, other = hampter_lib.hampter('db')(value), os.path.join(self.dir, 'other')
        os.mkdir(other)
        cached(1)
        hampter_lib.init('db', other)
        cached(1)
        self.assertEqual(self.runs(), 2)
        hampter_lib.init('db', self.dir)
        cached(1)
        self.assertEqual(self.runs(), 2)

    def test_after_the_file_was_deleted(self):
        cached = hampter_lib.hampter('db')(value)
        cached(1)
        os.remove(self.path)
        hampter_lib.init('db', self.dir)
        self.assertEqual(cached(1), value(1))
        self.assertEqual(self.runs(), 2)
        self.assertTrue(os.path.exists(self.path))

    def test_with_a_larger_map_size(self):
        hampter_lib.init('db', self.dir, map_size=2 ** 31)
        self.assertEqual(hampter_lib._instances['db'].info()['map_size'], 2 ** 31)

    def test_same_file_under_two_names(self):
        with self.assertRaisesRegex(lmdb.Error, 'already open in this process'):
            hampter_lib.init('./db', self.dir)
        self.assertEqual(hampter_lib.hampter('db')(value)(1), value(1))  # the first one is unaffected

    def test_same_file_from_two_separate_processes(self):
        code = ('import hampter_lib, sys, unit_tests as t\n'
                'hampter_lib.init("db", sys.argv[1]); f = hampter_lib.hampter("db")(t.value)\n'
                'assert all(f(i) == t.value(i) for i in range(5000))')
        procs = [subprocess.Popen([sys.executable, '-c', code, self.dir], cwd=HERE, stdout=subprocess.DEVNULL) for _ in range(2)]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0, 0])


class TestCorrectResults(HampterTest):
    def test_similar_arguments_are_kept_apart(self):
        cached = hampter_lib.hampter('db')(lambda x: repr(x))
        for arg in (1, 1.0, True, '1', b'1', 0.0, -0.0, None, 'None', 2**53, 2**53 + 1, 2**100, (1,), [1], math.nan, math.inf):
            for _ in range(2):
                self.assertEqual(cached(arg), repr(arg))

    def test_random_calls_match_the_plain_function(self):
        def plain(a, b=3, *rest, c=None, **kw):
            return repr((a, b, rest, c, sorted(kw.items())))
        cached, rnd = hampter_lib.hampter('db')(plain), random.Random(0)
        values = [0, 1, 1.0, True, None, '', '1', b'1', [1], (1,), {'a': 1}, {'a': '1'}]
        for _ in range(5000):
            args = rnd.choices(values, k=rnd.randrange(1, 5))
            kwargs = {k: rnd.choice(values) for k in rnd.sample(['c', 'd', 'e'], rnd.randrange(4))}
            self.assertEqual(cached(*args, **kwargs), plain(*args, **kwargs))

    def test_functions_with_the_same_name_are_kept_apart(self):
        cache = hampter_lib.hampter('db')
        plus, times = cache(lambda x: x + 1), cache(lambda x: x * 100)
        self.assertEqual([plus(5), times(5), plus(5), times(5)], [6, 500, 6, 500])

    def test_captured_variables_are_part_of_the_call(self):
        def adder(n):
            def add(x):
                return x + n
            return hampter_lib.hampter('db')(add)
        self.assertEqual([adder(1)(1), adder(1000)(1), adder(1)(1)], [2, 1001, 2])

    def test_captured_variable_that_changes(self):
        n = 1
        add = hampter_lib.hampter('db')(lambda x: x + n)
        self.assertEqual(add(1), 2)
        n = 10
        self.assertEqual(add(1), 11)

    def test_recursive_and_decorated_functions(self):
        @hampter_lib.hampter('db')
        def fib(n):
            return n if n < 2 else fib(n - 1) + fib(n - 2)
        self.assertEqual(fib(20), 6765)
        self.assertEqual(self.runs(), 21)  # once per n
        def twice(f):
            return lambda *a: f(*a) * 2
        self.assertEqual(hampter_lib.hampter('db')(twice(value))(1), value(1) * 2)

    def test_changing_a_returned_object_does_not_change_the_cache(self):
        cached = hampter_lib.hampter('db')(lambda: [1, 2])
        for _ in range(3):
            result = cached()
            self.assertEqual(result, [1, 2])
            result.append(3)

    def test_clear_only_affects_one_function(self):
        a, b = hampter_lib.hampter('db')(value), hampter_lib.hampter('db')(lambda x: x)
        a(1), a(2), b(1)
        a.clear()
        b(1)
        self.assertEqual(self.runs(), 3)
        a(1), a(2)
        self.assertEqual(self.runs(), 5)


class TestCaching(HampterTest):
    def test_runs_once_however_the_call_is_written(self):
        def f(a, b=3):
            return None  # None must be cached like any other result
        cached = hampter_lib.hampter('db')(f)
        cached(1), cached(1, 3), cached(a=1), cached(b=3, a=1)
        self.assertEqual(self.runs(), 1)

    def test_exceptions_are_not_cached(self):
        def fail(x):
            raise KeyError(x)
        cached = hampter_lib.hampter('db')(fail)
        for _ in range(2):
            with self.assertRaises(KeyError):
                cached(1)
        self.assertEqual(self.runs(), 2)

    def test_results_are_found_by_a_new_process(self):
        code = ('import hampter_lib, sys, unit_tests as t\n'
                'def f(x): return x in {"a", "b", "c", "d"}\n'
                'hampter_lib.init("db", sys.argv[1]); hampter_lib.hampter("db")(f)("a"); hampter_lib.hampter("db")(t.value)(1)')
        self.close()
        out = [subprocess.run([sys.executable, '-c', code, self.dir], cwd=HERE, capture_output=True, text=True, check=True,
                              env={**os.environ, 'PYTHONHASHSEED': seed}).stdout for seed in '123']
        self.assertEqual([o.count('Before execution') for o in out], [2, 0, 0])

    def test_ttl(self):
        cached = hampter_lib.hampter('db', ttl=10)(value)
        now = time.time()
        for later, runs in ((0, 1), (9, 1), (11, 2), (20, 2), (22, 3)):
            with mock.patch.object(hampter_lib.time, 'time', lambda: now + later):
                self.assertEqual(cached(1), value(1))
            self.assertEqual(self.runs(), runs, f'after {later}s')

    def test_no_ttl_keeps_results_forever(self):
        cached = hampter_lib.hampter('db')(value)
        cached(1)
        with mock.patch.object(hampter_lib.time, 'time', lambda: 1e11):
            cached(1)
        self.assertEqual(self.runs(), 1)


class Car:
    def __init__(self, color, year):
        self.color, self.year = color, year

    @hampter_lib.hampter('db')
    def title(self, prefix=''):
        return f'{prefix}{self.color} car, {self.year}'

    @hampter_lib.hampter('db')
    def paint(self, color):
        self.color = color


class Truck(Car):
    def title(self):
        return 'truck: ' + super().title()


class TestInstanceMethods(HampterTest):
    def test_same_instance_is_cached(self):
        car = Car('red', 2020)
        self.assertEqual([car.title(), car.title()], ['red car, 2020'] * 2)
        self.assertEqual(self.runs(), 1)

    def test_instances_with_different_values_are_kept_apart(self):
        cars = [Car('red', 2020), Car('blue', 2020), Car('red', 2021), Car('red', '2020')]
        for _ in range(2):
            self.assertEqual([c.title() for c in cars], ['red car, 2020', 'blue car, 2020', 'red car, 2021', 'red car, 2020'])
        self.assertEqual(self.runs(), 4)

    def test_instances_with_equal_values_share_results(self):
        Car('red', 2020).title(), Car('red', 2020).title()
        self.assertEqual(self.runs(), 1)

    def test_changing_an_instance_variable(self):
        car = Car('red', 2020)
        car.title()
        car.year = 2021
        self.assertEqual(car.title(), 'red car, 2021')
        car.year = 2020
        self.assertEqual(car.title(), 'red car, 2020')
        self.assertEqual(self.runs(), 2)  # the 2020 result was still there

    def test_arguments_and_instance_both_count(self):
        red, blue = Car('red', 1), Car('blue', 1)
        for _ in range(2):
            self.assertEqual([red.title('a '), red.title('b '), blue.title(prefix='a ')], ['a red car, 1', 'b red car, 1', 'a blue car, 1'])
        self.assertEqual(self.runs(), 3)

    def test_subclass(self):
        for _ in range(2):
            self.assertEqual([Car('red', 1).title(), Truck('red', 1).title()], ['red car, 1', 'truck: red car, 1'])

    def test_instance_that_cannot_be_a_key(self):
        car = Car('red', 1)
        car.lock = threading.Lock()
        with self.assertRaisesRegex(TypeError, 'cannot build a cache key for Car.title.*lock'):
            car.title()

    def test_changes_to_the_instance_are_not_replayed(self):
        """Why methods that modify self should not be cached."""
        first, second = Car('red', 1), Car('red', 1)
        first.paint('green'), second.paint('green')
        self.assertEqual([first.color, second.color], ['green', 'red'])


class Shop:
    currency = 'EUR'
    discounts = [10]
    visits = 0  # not used by any cached method
    _open_file = None

    @hampter_lib.hampter('db')
    def price(self):
        return f'5 {self.currency}'

    @hampter_lib.hampter('db')
    def label(self):  # reaches currency only through other methods
        return f'{self.format_price()} {self.kind}'

    def format_price(self):
        return f'<{self.currency}>'

    @property
    def kind(self):
        return 'shop'

    @hampter_lib.hampter('db')
    def best_discount(self):
        return max(self.discounts)

    @classmethod
    @hampter_lib.hampter('db')
    def describe(cls):
        return f'{cls.__name__} {cls.currency}'

    @hampter_lib.hampter('db')
    def file(self):
        return self._open_file is None


class Bakery(Shop):
    pass


def _recursive_method():
    def method(self, n):
        return self.currency if n == 0 else helper(self, n)
    def helper(self, n):
        return method(self, n - 1)
    method.__qualname__ = 'Shop.recursive'
    return hampter_lib.hampter('db')(method)


class TestClassVariables(HampterTest):
    def check(self, method, before, change, after):
        """The result follows the class, is cached on both sides, and the old one is found again."""
        for _ in range(2):
            self.assertEqual(method(), before)
            with change():
                self.assertEqual(method(), after)
        self.assertEqual(self.runs(), 2)

    def test_changed_class_variable(self):
        self.check(Shop().price, '5 EUR', lambda: mock.patch.object(Shop, 'currency', 'USD'), '5 USD')

    def test_changed_on_the_parent_class(self):
        self.check(Bakery().price, '5 EUR', lambda: mock.patch.object(Shop, 'currency', 'USD'), '5 USD')

    def test_overridden_on_the_subclass(self):
        self.check(Bakery().price, '5 EUR', lambda: mock.patch.object(Bakery, 'currency', 'USD', create=True), '5 USD')

    def test_used_through_another_method(self):
        self.check(Shop().label, '<EUR> shop', lambda: mock.patch.object(Shop, 'currency', 'USD'), '<USD> shop')

    def test_changed_helper_method(self):
        self.check(Shop().label, '<EUR> shop', lambda: mock.patch.object(Shop, 'format_price', lambda self: 'free'), 'free shop')

    def test_changed_property(self):
        self.check(Shop().label, '<EUR> shop', lambda: mock.patch.object(Shop, 'kind', property(lambda self: 'store')), '<EUR> store')

    def test_classmethod(self):
        self.check(Shop.describe, 'Shop EUR', lambda: mock.patch.object(Shop, 'currency', 'USD'), 'Shop USD')
        self.assertEqual(Bakery.describe(), 'Bakery EUR')

    def test_changed_in_place(self):
        with mock.patch.object(Shop, 'discounts', [10]):
            self.assertEqual(Shop().best_discount(), 10)
            Shop.discounts.append(50)
            self.assertEqual(Shop().best_discount(), 50)

    def test_unused_class_variable_does_not_rerun(self):
        Shop().price()
        with mock.patch.object(Shop, 'visits', 1):
            Shop().price()
        self.assertEqual(self.runs(), 1)

    def test_class_variable_that_cannot_be_a_key(self):
        self.assertTrue(Shop().file())
        with mock.patch.object(Shop, '_open_file', threading.Lock()):
            with self.assertRaisesRegex(TypeError, 'cannot build a cache key for Shop.file.*lock'):
                Shop().file()
            self.assertEqual(Shop().price(), '5 EUR')  # methods that don't use it still work

    def test_methods_that_call_each_other(self):
        with mock.patch.object(Shop, 'recursive', _recursive_method(), create=True):
            self.assertEqual(Shop().recursive(3), 'EUR')

    def test_found_by_a_new_process(self):
        code = ('import hampter_lib, sys, unit_tests as t\n'
                'hampter_lib.init("db", sys.argv[1]); s = t.Shop(); s.price(); s.label(); s.describe(); s.best_discount()')
        self.close()
        out = [subprocess.run([sys.executable, '-c', code, self.dir], cwd=HERE, capture_output=True, text=True, check=True,
                              env={**os.environ, 'PYTHONHASHSEED': seed}).stdout for seed in '123']
        self.assertEqual([o.count('Before execution') for o in out], [4, 0, 0])


class TestDefaultInstance(HampterTest):
    def entries(self, name):
        return hampter_lib._instances[name].stat()['entries']

    def test_without_a_name_uses_the_default(self):
        hampter_lib.init('second', self.dir)  # a plain init does not change the default
        self.assertEqual(hampter_lib.hampter()(value)(1), value(1))
        self.assertEqual([self.entries('db'), self.entries('second')], [1, 0])

    def test_all_ways_to_write_it(self):
        for cached in (hampter_lib.hampter(value), hampter_lib.hampter()(value), hampter_lib.hampter(ttl=60)(value), hampter_lib.hampter('db')(value)):
            self.assertEqual(cached(1), value(1))
            self.assertEqual(cached.__name__, 'value')
        self.assertEqual(self.runs(), 1)

    def test_decorated_before_init_default(self):
        self.close()
        cached = hampter_lib.hampter()(value)
        hampter_lib.initDefault('db', self.dir)
        self.assertEqual(cached(1), value(1))
        self.assertEqual(self.entries('db'), 1)

    def test_follows_a_later_init_default_but_a_name_does_not(self):
        unnamed, named = hampter_lib.hampter()(value), hampter_lib.hampter('db')(value)
        hampter_lib.initDefault('second.mdb', self.dir)
        unnamed(1), named(2), named(3)
        self.assertEqual([self.entries('db'), self.entries('second')], [2, 1])

    def test_init_default_on_an_open_instance(self):
        hampter_lib.init('second', self.dir)
        hampter_lib.initDefault('second', self.dir)
        hampter_lib.hampter()(value)(1)
        self.assertEqual([self.entries('db'), self.entries('second')], [0, 1])

    def test_failed_init_default_keeps_the_old_one(self):
        with self.assertRaises(FileNotFoundError):
            hampter_lib.initDefault('bad', os.path.join(self.dir, 'missing'))
        hampter_lib.hampter()(value)(1)
        self.assertEqual(self.entries('db'), 1)


def _version(n, extra=''):
    """The function f as it looks after its n-th edit."""
    scope = {'__name__': 'edited'}
    exec(f'def f(x{extra}): return x, {n}', scope)
    return scope['f']


class TestRerunOnEdit(HampterTest):
    def results(self, cache, versions=(1, 2)):
        return [cache(_version(n))(0)[1] for n in versions]

    def test_on_by_default(self):
        self.assertEqual(self.results(hampter_lib.hampter()), [1, 2])
        self.assertEqual(self.results(hampter_lib.hampter('db')), [1, 2])
        self.assertEqual(self.runs(), 2)  # once per edit

    def test_off_in_the_decorator(self):
        cache = hampter_lib.hampter(rerun_on_edit=False)
        self.assertEqual(self.results(cache), [1, 1])
        self.assertEqual(cache(_version(3))(5), (5, 3))  # other arguments still run
        self.assertEqual(cache(_version(4, ', y=1'))(5), (5, 4))  # and so does a new argument
        cache(_version(1)).clear()
        self.assertEqual(self.results(cache, [2]), [2])

    def test_per_instance(self):
        hampter_lib.init('second', self.dir)
        hampter_lib.setDefaultRerunOnEdit(False, 'second.mdb')
        self.assertEqual(self.results(hampter_lib.hampter('second')), [1, 1])
        self.assertEqual(self.results(hampter_lib.hampter()), [1, 2])
        self.assertEqual(self.results(hampter_lib.hampter('second', rerun_on_edit=True)), [1, 2])  # the decorator wins

    def test_default_instance(self):
        cache = hampter_lib.hampter()
        hampter_lib.setDefaultRerunOnEdit(False)
        self.assertEqual(self.results(cache), [1, 1])
        hampter_lib.setDefaultRerunOnEdit(True)  # also applies to functions that are already decorated
        self.assertEqual(self.results(cache), [1, 2])

    def test_default_instance_before_it_is_opened(self):
        self.close()
        hampter_lib.setDefaultRerunOnEdit(False)
        with mock.patch.object(hampter_lib, 'DB_DIR', os.path.join(self.dir, 'default')):
            self.assertEqual(self.results(hampter_lib.hampter()), [1, 1])

    def test_off_still_uses_captured_variables(self):
        def adder(n):
            return hampter_lib.hampter(rerun_on_edit=False)(lambda x: x + n)
        self.assertEqual([adder(1)(1), adder(10)(1)], [2, 11])

    def test_off_inside_another_decorator(self):
        def other(func):
            return functools.wraps(func)(lambda *args: func(*args))
        self.assertEqual(self.results(lambda f: hampter_lib.hampter(rerun_on_edit=False)(other(f))), [1, 1])

    def test_off_for_a_method(self):
        def edited(n):
            scope = {'__name__': __name__}
            exec(f'class Shop:\n def helper(self): return {n}\n def f(self): return self.helper(), {n}', scope)
            return scope['Shop']
        for rerun, expected in ((False, [(1, 1), (1, 1)]), (True, [(1, 1), (2, 2)])):
            results = []
            for n in (1, 2):
                cls = edited(n)
                with mock.patch.dict(globals(), Shop=cls):
                    results.append(hampter_lib.hampter(rerun_on_edit=rerun)(cls.f)(cls()))
            self.assertEqual(results, expected)


class TestPersistent(HampterTest):
    def entries(self, name='db'):
        return hampter_lib._instances[name].stat()['entries']

    def test_on_by_default(self):
        hampter_lib.hampter()(value)(1)
        self.assertEqual(self.entries(), 1)

    def test_off_in_the_decorator(self):
        cached = hampter_lib.hampter(persistent=False)(value)
        self.assertEqual([cached(1), cached(1)], [value(1)] * 2)
        self.assertEqual((self.runs(), self.entries()), (1, 0))

    def test_off_is_gone_in_a_new_process(self):
        code = ('from src.hampter import hampter_lib; import sys\n'
                'def f(x): return x\n'
                'hampter_lib.initDefault("db", sys.argv[1]); f = hampter_lib.hampter(persistent=sys.argv[2] == "on")(f); f(1); f(1)')
        self.close()
        for flag, expected in (('off', [1, 1]), ('on', [1, 0])):
            out = [subprocess.run([sys.executable, '-c', code, self.dir, flag], cwd=os.path.dirname(HERE), capture_output=True,
                                  text=True, check=True).stdout for _ in range(2)]
            self.assertEqual([o.count('Before execution') for o in out], expected)

    def test_per_instance(self):
        hampter_lib.init('second', self.dir)
        hampter_lib.setDefaultPersistent(False, 'second.mdb')
        hampter_lib.hampter('second')(value)(1), hampter_lib.hampter()(value)(1)
        self.assertEqual((self.entries('second'), self.entries()), (0, 1))
        hampter_lib.hampter('second', persistent=True)(value)(1)  # the decorator wins
        self.assertEqual(self.entries('second'), 1)
        self.assertEqual(self.runs(), 3)  # instances do not share results

    def test_default_instance_without_init_creates_no_file(self):
        self.close()
        hampter_lib.setDefaultPersistent(False)
        folder = os.path.join(self.dir, 'default')
        with mock.patch.object(hampter_lib, 'DB_DIR', folder):
            cached = hampter_lib.hampter()(value)
            cached(1), cached(1), cached.clear()
        self.assertEqual(self.runs(), 1)
        self.assertFalse(os.path.exists(folder))

    def test_off_with_the_other_features(self):
        cached = hampter_lib.hampter(persistent=False, ttl=60)(lambda: [1])
        cached().append(2)
        self.assertEqual(cached(), [1])  # changing a returned object does not change the cache
        cached(hampter_force_generate=True)
        self.assertEqual(self.runs(), 2)
        with mock.patch.object(time, 'time', return_value=time.time() + 61):
            cached()
        self.assertEqual(self.runs(), 3)
        other = hampter_lib.hampter(persistent=False)(value)
        other(1), cached.clear(), other(1)
        self.assertEqual(self.runs(), 4)
        cached()
        self.assertEqual(self.runs(), 5)

    def test_clear_forgets_both_kinds(self):
        saved, temporary = hampter_lib.hampter()(value), hampter_lib.hampter(persistent=False)(value)
        saved(1), temporary(1), temporary.clear(), saved(1), temporary(1)
        self.assertEqual(self.runs(), 4)


class TestWithoutInit(HampterTest):
    def setUp(self):
        super().setUp()
        self.close()
        self.default = os.path.join(self.dir, 'default')  # never touch the real default cache
        patch = mock.patch.object(hampter_lib, 'DB_DIR', self.default)
        patch.start()
        self.addCleanup(patch.stop)

    def test_uses_the_default_cache(self):
        cached = hampter_lib.hampter()(value)
        self.assertFalse(os.path.exists(self.default))  # decorating alone creates nothing
        cached(1), cached(1)
        self.assertEqual(self.runs(), 1)
        self.assertIn('hampter_default_cache.mdb', os.listdir(self.default))
        self.close()
        cached(1)
        self.assertEqual(self.runs(), 1)  # still there after a restart

    def test_plain_init_does_not_replace_it(self):
        hampter_lib.init('db', self.dir)
        hampter_lib.hampter()(value)(1)
        self.assertIn('hampter_default_cache.mdb', os.listdir(self.default))

    def test_init_default_replaces_it(self):
        cached = hampter_lib.hampter()(value)
        cached(1)
        hampter_lib.initDefault('db', self.dir)
        cached(1)
        self.assertEqual(self.runs(), 2)

    def test_init_default_can_change_only_the_size(self):
        hampter_lib.initDefault(map_size=2 ** 31)
        self.assertEqual(hampter_lib._instances['hampter_default_cache'].info()['map_size'], 2 ** 31)
        self.assertIn('hampter_default_cache.mdb', os.listdir(self.default))

    def test_first_calls_from_many_threads(self):
        cached, results, barrier = hampter_lib.hampter()(value), [], threading.Barrier(8)
        def work(i):
            barrier.wait()
            results.append(cached(i) == value(i))
        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(results, [True] * 8)

    def test_init_without_a_folder_uses_the_default_folder(self):
        hampter_lib.init('mine')
        self.assertIn('mine.mdb', os.listdir(self.default))

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_default_folder_is_private(self):
        hampter_lib.hampter()(value)(1)
        self.assertEqual(os.stat(self.default).st_mode & 0o777, 0o700)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_untrusted_default_folder_is_refused(self):
        cached = hampter_lib.hampter()(value)
        os.mkdir(self.default)
        os.chmod(self.default, 0o777)
        with self.assertRaisesRegex(PermissionError, 'does not trust'):
            cached(1)
        os.chmod(self.default, 0o700)
        with mock.patch.object(os, 'getuid', return_value=os.getuid() + 1), self.assertRaisesRegex(PermissionError, 'does not trust'):
            cached(1)
        os.rename(self.default, self.default + '2')
        os.symlink(self.default + '2', self.default)
        with self.assertRaisesRegex(PermissionError, 'does not trust'):
            cached(1)


class TestFileExtension(HampterTest):
    def test_added_when_missing(self):
        for name, file in (('a', 'a.mdb'), ('b.mdb', 'b.mdb'), ('v1.2', 'v1.2.mdb')):
            with self.subTest(name=name):
                hampter_lib.init(name, self.dir)
                self.assertIn(file, os.listdir(self.dir))
                self.assertEqual(hampter_lib.hampter(name)(value)(1), value(1))

    def test_with_and_without_it_is_the_same_cache(self):
        hampter_lib.init('db.mdb', self.dir)
        hampter_lib.hampter('db')(value)(1), hampter_lib.hampter('db.mdb')(value)(1)
        self.assertEqual(self.runs(), 1)


_calls = []


def numbered(x, y=0):  # returns a new number each time it really runs
    _calls.append(x)
    return x, y, len(_calls)


def fails_if_full(x):
    if _calls:
        raise OSError('failed')
    return x


def with_kwargs(**kwargs):
    return kwargs


class TestForceGenerate(HampterTest):
    def setUp(self):
        super().setUp()
        _calls.clear()
        self.addCleanup(hampter_lib.setForceGenerateVariableName, 'hampter_force_generate')

    def test_replaces_the_cached_result(self):
        cached = hampter_lib.hampter()(numbered)
        self.assertEqual(cached(1), (1, 0, 1))
        self.assertEqual(cached(1, hampter_force_generate=False), (1, 0, 1))
        self.assertEqual(cached(1, hampter_force_generate=True), (1, 0, 2))
        self.assertEqual(cached(1), (1, 0, 2))
        self.assertEqual(cached(y=0, x=1, hampter_force_generate=True), (1, 0, 3))  # same call, written differently
        self.assertEqual(cached(1), (1, 0, 3))

    def test_as_an_extra_positional_argument(self):
        cached = hampter_lib.hampter()(numbered)
        self.assertEqual(cached(1, 0), (1, 0, 1))
        self.assertEqual(cached(1, 0, True), (1, 0, 2))
        self.assertEqual(cached(1, 0, False), (1, 0, 2))
        self.assertEqual(cached(1, 0), (1, 0, 2))
        self.assertEqual(cached(1, True), (1, True, 3))  # fills y, does not force
        self.assertEqual(cached(1, True), (1, True, 3))
        car = Car('red', 2020)
        car.title(), car.title(True), car.title()
        self.assertEqual(self.runs(), 5)

    def test_positional_with_keyword_only_and_star_args(self):
        def keyword_only(x, *, k):
            return x, k
        def star(*args):
            return args
        cached = hampter_lib.hampter()(keyword_only)
        self.assertEqual([cached(1, k=2), cached(1, True, k=2)], [(1, 2)] * 2)
        self.assertEqual(self.runs(), 2)
        cached = hampter_lib.hampter()(star)
        self.assertEqual(cached(1, True), (1, True))  # belongs to *args, only the keyword can force
        self.assertEqual(cached(1, True, hampter_force_generate=True), (1, True))
        self.assertEqual(self.runs(), 4)

    def test_too_many_arguments_is_still_an_error(self):
        cached = hampter_lib.hampter()(numbered)
        for args, kwargs in (((1, 0, 5), {}), ((1, 0, None), {}), ((1, 0, True, True), {}), ((1, 0, True), {'hampter_force_generate': True})):
            with self.assertRaisesRegex(TypeError, 'too many positional arguments'):
                cached(*args, **kwargs)
        self.assertEqual(_calls, [])

    def test_name_overlap_fails_when_decorating(self):
        def f(x, hampter_force_generate):
            return x, hampter_force_generate
        with self.assertRaisesRegex(TypeError, "own argument 'hampter_force_generate'.*setForceGenerateVariableName"):
            hampter_lib.hampter()(f)
        hampter_lib.setForceGenerateVariableName('refresh')
        cached = hampter_lib.hampter()(f)
        self.assertEqual(cached(1, 2), (1, 2))
        self.assertEqual(cached(1, hampter_force_generate=2, refresh=True), (1, 2))
        self.assertEqual(self.runs(), 2)

    def test_only_affects_that_call(self):
        cached = hampter_lib.hampter()(numbered)
        cached(1), cached(2)
        cached(1, hampter_force_generate=True)
        self.assertEqual(cached(2), (2, 0, 2))

    def test_ignores_and_restarts_the_ttl(self):
        cached = hampter_lib.hampter(ttl=100)(numbered)
        now = time.time()
        with mock.patch('time.time', side_effect=lambda: now):
            cached(1)
            now += 60  # still valid
            self.assertEqual(cached(1, hampter_force_generate=True), (1, 0, 2))
            now += 60  # the first result would have expired by now
            self.assertEqual(cached(1), (1, 0, 2))
            now += 60
            self.assertEqual(cached(1), (1, 0, 3))

    def test_failed_run_keeps_the_old_result(self):
        cached = hampter_lib.hampter()(fails_if_full)
        self.assertEqual(cached(1), 1)
        _calls.append('full')
        with self.assertRaises(OSError):
            cached(1, hampter_force_generate=True)
        self.assertEqual(cached(1), 1)

    def test_methods(self):
        car = Car('red', 2020)
        car.title(), car.title(hampter_force_generate=True), car.title()
        self.assertEqual(self.runs(), 2)

    def test_not_passed_to_the_function(self):
        self.assertEqual(hampter_lib.hampter()(with_kwargs)(a=1, hampter_force_generate=True), {'a': 1})

    def test_rename(self):
        cached = hampter_lib.hampter()(numbered)  # decorated before the rename
        cached(1)
        hampter_lib.setForceGenerateVariableName('refresh')
        self.assertEqual(cached(1), (1, 0, 1))  # renaming keeps the cache
        self.assertEqual(cached(1, refresh=True), (1, 0, 2))
        with self.assertRaises(TypeError):
            cached(1, hampter_force_generate=True)

    def test_function_with_its_own_argument_of_that_name(self):
        def f(x, force_generate=False):
            return x, force_generate
        cached = hampter_lib.hampter()(f)
        self.assertEqual(cached(1, force_generate=True), (1, True))
        with self.assertRaisesRegex(TypeError, "own argument 'force_generate'.*setForceGenerateVariableName"):
            hampter_lib.setForceGenerateVariableName('force_generate')

    def test_rename_overlapping_any_decorated_function(self):
        def add(a, b):
            return a + b
        def star(*items, key=None, **options):
            return items
        class Local:
            @hampter_lib.hampter()
            def method(self, inner):
                return inner
        first, second, other = hampter_lib.hampter()(add), hampter_lib.hampter('db', ttl=60)(star), hampter_lib.hampter()(numbered)
        for name, func in (('a', 'add'), ('b', 'add'), ('items', 'star'), ('key', 'star'), ('options', 'star'), ('inner', 'Local.method'), ('y', 'numbered')):
            with self.assertRaisesRegex(TypeError, f"{func} has its own argument '{name}'"):
                hampter_lib.setForceGenerateVariableName(name)
        self.assertEqual([first(1, 2), first(1, 2, hampter_force_generate=True)], [3, 3])  # the old name still works
        self.assertEqual(self.runs(), 2)

    def test_deleted_functions_do_not_block_a_name(self):
        def f(only_here):
            return only_here
        cached = hampter_lib.hampter()(f)
        with self.assertRaises(TypeError):
            hampter_lib.setForceGenerateVariableName('only_here')
        del cached
        gc.collect()
        hampter_lib.setForceGenerateVariableName('only_here')

    def test_invalid_names(self):
        for name in ('', 'not valid', '1st', 'class', None, 5):
            with self.assertRaises(ValueError):
                hampter_lib.setForceGenerateVariableName(name)


class TestErrors(HampterTest):
    def test_not_initialized(self):
        with self.assertRaisesRegex(RuntimeError, "'nope' is not initialized, call hampter_lib.init"):
            hampter_lib.hampter('nope')(value)(1)

    def test_invalid_ttl(self):
        for ttl in (0, -2, -0.5, math.nan):
            with self.subTest(ttl=ttl), self.assertRaisesRegex(ValueError, 'ttl must be'):
                hampter_lib.hampter('db', ttl=ttl)

    def test_missing_folder(self):
        with self.assertRaisesRegex(FileNotFoundError, 'folder does not exist: .*missing'):
            hampter_lib.init('x', os.path.join(self.dir, 'missing'))

    def test_wrong_arguments(self):
        with self.assertRaisesRegex(TypeError, "missing a required argument: 'i'"):
            hampter_lib.hampter('db')(value)()

    def test_argument_that_cannot_be_a_key(self):
        cached = hampter_lib.hampter('db')(value)
        with self.assertRaisesRegex(TypeError, 'cannot build a cache key.*lock'):
            cached(threading.Lock())
        self.assertEqual(self.runs(), 0)  # fails before doing any work

    def test_result_that_cannot_be_stored_is_still_returned(self):
        with self.assertWarnsRegex(UserWarning, 'cannot cache the result'):
            self.assertEqual(next(hampter_lib.hampter('db')(lambda: (i for i in [7]))()), 7)

    def test_full_database_still_returns_results(self):
        hampter_lib.init('tiny', self.dir, map_size=2 ** 16)
        cached = hampter_lib.hampter('tiny')(lambda i: bytes([i]) * 20_000)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            for i in list(range(10)) * 2:
                self.assertEqual(cached(i), bytes([i]) * 20_000)
        self.assertIn('is full', str(caught[0].message))


def _child(start, queue):
    cached = hampter_lib.hampter('db')(value)
    with contextlib.redirect_stdout(io.StringIO()):
        queue.put(all(cached(i % 2000) == value(i % 2000) for i in range(start, start + 5000)))


class TestSharedUse(HampterTest):
    def test_threads(self):
        cached, ok = hampter_lib.hampter('db')(value), []
        work = lambda: ok.append(all(cached(i) == value(i) for i in range(2000)))
        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(ok, [True] * 8)

    @unittest.skipUnless(hasattr(os, 'fork'), 'needs fork')
    def test_forked_processes(self):
        ctx = multiprocessing.get_context('fork')
        queue = ctx.Queue()
        procs = [ctx.Process(target=_child, args=(i * 200, queue)) for i in range(8)]
        [p.start() for p in procs]
        self.assertEqual([queue.get(timeout=60) for _ in procs], [True] * 8)
        [p.join() for p in procs]

    @unittest.skipUnless(hasattr(signal, 'SIGKILL'), 'needs SIGKILL')
    def test_killed_writer_does_not_damage_the_database(self):
        code = ('import hampter_lib, sys, unit_tests as t\n'
                'hampter_lib.init("db", sys.argv[1]); f = hampter_lib.hampter("db")(t.value); i = 0\n'
                'while True: f(i); i += 1')
        self.close()
        for _ in range(5):
            p = subprocess.Popen([sys.executable, '-c', code, self.dir], cwd=HERE, stdout=subprocess.DEVNULL)
            time.sleep(0.4)
            p.kill()
            p.wait()
        hampter_lib.init('db', self.dir)
        entries = hampter_lib._instances['db'].stat()['entries']
        self.assertGreater(entries, 100)
        cached = hampter_lib.hampter('db')(value)
        for i in range(entries + 10):
            self.assertEqual(cached(i), value(i))


class TestPerformance(HampterTest):
    """Limits are about 10x looser than measured, to catch real regressions but not a busy machine."""
    def median_us(self, func, args):
        times = []
        for a in args:
            t = time.perf_counter_ns()
            func(a)
            times.append(time.perf_counter_ns() - t)
        return statistics.median(times) / 1000

    def test_speed_and_size(self):
        cached = hampter_lib.hampter('db')(value)
        self.assertLess(self.median_us(cached, range(200)), 100, 'first calls are slow')
        for i in range(200, 20_000):
            cached(i)
        hampter_lib.init('small', self.dir)
        cached_small = hampter_lib.hampter('small')(value)
        for i in range(200):
            cached_small(i)
        # Short alternating rounds, so a busy machine or a move to a slower CPU core affects both databases alike
        rounds = [(self.median_us(cached_small, range(200)), self.median_us(cached, random.sample(range(20_000), 200))) for _ in range(51)]
        self.assertLess(min(large for _, large in rounds), 40, 'cached calls are slow')
        self.assertLess(statistics.median(large / small for small, large in rounds), 2, 'cached calls slow down as the database grows')
        self.assertLess(os.stat(self.path).st_size / 20_000, 500, 'too many bytes per entry')

    def test_slow_function_is_only_slow_once(self):
        cached = hampter_lib.hampter('db')(lambda: time.sleep(0.2))
        cached()
        t = time.perf_counter()
        for _ in range(100):
            cached()
        self.assertLess(time.perf_counter() - t, 0.2)
        self.assertEqual(self.runs(), 1)


if __name__ == '__main__':
    unittest.main()
