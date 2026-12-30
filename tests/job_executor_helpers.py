from __future__ import annotations


class InlineExecutor:
    def submit(self, operation, *args):
        operation(*args)


class DeferredExecutor:
    def __init__(self):
        self.tasks = []

    def submit(self, operation, *args):
        self.tasks.append((operation, args))
