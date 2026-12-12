import contextvars
import threading
import unittest

import monitorio
from monitorio import scope


def unit_of_work():
    with scope.isolated() as inner:
        yield inner


class IsolatedScopeTests(unittest.TestCase):
    """isolated() and use() are entered and left by code the SDK does not control, such as a
    generator or a FastAPI ``yield`` dependency, whose two halves can run in different contexts."""

    def test_block_left_on_another_thread_does_not_raise(self):
        work = unit_of_work()
        next(work)
        errors = []

        def finish():
            try:
                next(work, None)
            except Exception as e:
                errors.append(e)
        thread = threading.Thread(target=finish)
        thread.start()
        thread.join()
        self.assertEqual(errors, [])

    def test_block_left_in_an_unrelated_context_leaves_that_context_alone(self):
        work = unit_of_work()
        entered, other = contextvars.copy_context(), contextvars.copy_context()
        inner = entered.run(next, work)
        mine = scope.Scope()
        other.run(scope._current.set, mine)
        other.run(next, work, None)
        self.assertIs(other.run(scope.current), mine)
        self.assertIs(entered.run(scope.current), inner)

    def test_block_left_in_a_copy_of_its_context_stops_using_its_scope_there(self):
        work = unit_of_work()
        entered = contextvars.copy_context()
        before = entered.run(scope.current)
        inner = entered.run(next, work)
        copied = entered.run(contextvars.copy_context)
        self.assertIs(copied.run(scope.current), inner)
        copied.run(next, work, None)
        self.assertIs(copied.run(scope.current), before)

    def test_block_left_where_it_was_entered_restores_the_previous_scope(self):
        before = scope.current()
        with scope.isolated() as inner:
            monitorio.set_tag('tenant', 'acme')
            self.assertIs(scope.current(), inner)
        self.assertIs(scope.current(), before)
        self.assertNotIn('tenant', before.tags)
