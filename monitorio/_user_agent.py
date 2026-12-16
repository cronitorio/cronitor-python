import platform

from ._version import __version__


def _build():
    runtime = ['python/' + platform.python_version()]
    system = platform.system().lower()
    machine = platform.machine()
    if system:
        runtime.append(system + '/' + machine if machine else system)
    return 'monitorio-python/%s (%s)' % (__version__, '; '.join(runtime))


# monitorio-python/<version> (python/<python-version>; <os>/<arch>)
USER_AGENT = _build()
