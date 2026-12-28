<img src="BigeyesHamster.png" width="160" alt="Hamster with big eyes">

# hampter

Quick & Dirty Persistent Function Output Memoizer. 
Stores function results on disk (in [LMDB](https://lmdb.readthedocs.io)), so slow calls run only once, even across application restarts and system restarts.

```python
from hampter.hampter_lib import hampter

@hampter()
def add(a, b):
    return a + b

add(5, 3)  # runs
add(5, 3)  # result is cached from default hampter cache
```

### Features
- Named instances of Hampter for caching namespace/versioning ([`name='some_hampter_instance_name_here'`](#use-several-caches))
- Time To Live (TTL) on cached responses ([`ttl=60`](#expire-results))
- Cache index includes function body or not ([`rerun_on_edit=False`](#rerun-after-editing-a-function))
- Keep results on disk across restarts (default), or only in memory until Python exits ([`persistent=False`](#forget-results-when-python-exits))

### Installation

Install the latest hampter version with:

```sh
pip install hampter
```

### Why?
In my machine learning tasks I have a lot of feature engineering functions that take a while to finish and I don't want to manage a seperate database/store.

### Considerations
Because this is Quick & Dirty:
- Results are stored with `pickle`, so only open cache files you trust.
- This is designed for single threaded applications.

### Omri's TODO:
- Add package website so our README can have a cute hampter png :)
- Implement proper docs page :)
- Add Github project flow to pypi  
- Document weird behaviors to consider (eg. calling function that has differnet outputs for concurrent calls that depend on external global variables/other paramters that aren't documented in argumentrs/self instance variables state)
- Improve decorator flag/arg names?
- CLI Tool?
- Logging?
- Steal flask's 'app' inteface (see https://pypi.org/project/Flask/ under 'Simple Example')
