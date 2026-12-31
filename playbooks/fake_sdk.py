"""Fake sandbox SDK for playbook tests: answers prom.query by the first matching substring, in order."""


class _Prom:
    def __init__(self, rules, queries):
        self.rules, self.queries = rules, queries

    def query(self, q, cluster_wide=False):
        self.queries.append(q)
        for k, rows in self.rules.items():
            if k in q:
                return [{"labels": lab, "value": v} for lab, v in rows]
        return []


class _Events:
    def __init__(self, events):
        self._events = events

    def list(self, since_s=3600):
        return list(self._events)


class FakeSdk:
    def __init__(self, rules, events=(), namespace="demo"):
        self.namespace, self.queries = namespace, []
        self.prom = _Prom(rules, self.queries)
        self.events = _Events(events)


def load_run(test_file):
    """The `run` function of the playbook next to `test_file` (playbook dirs are not Python packages)."""
    import importlib.util
    from pathlib import Path

    path = Path(test_file).with_name("run.py")
    spec = importlib.util.spec_from_file_location(f"playbook_{path.parent.name.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run
