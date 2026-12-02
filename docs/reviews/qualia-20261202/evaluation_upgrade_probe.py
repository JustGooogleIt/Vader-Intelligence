"""Create an offline synthetic evaluation on an old checkout, then verify after upgrade.

Run from the relevant checkout with its pinned Python environment:
  <old-python> <probe-path> create /absolute/disposable-v3.sqlite3
  <new-python> <probe-path> verify /absolute/disposable-v3.sqlite3
The create command expects this checkout's `tests` and `tests/evaluation` paths.
Only disposable synthetic data is written. No venue or network access is used.
"""

import json
import sys
from pathlib import Path

from vader_intelligence.storage import Store


def create(path):
    from vader_intelligence.config import Config

    sys.path.insert(0, str(Path.cwd() / "tests"))
    sys.path.insert(0, str(Path.cwd() / "tests" / "evaluation"))
    from test_materialization import at, evaluate_at, forward_slice

    if path.exists():
        raise ValueError("refusing to overwrite an existing archive")
    config = Config(database=str(path), min_free_bytes=1)
    store = Store(str(path), min_free_bytes=1)
    try:
        forward_slice(store, config)
        result = evaluate_at(store, at(23, 40), view="forward-shadow")
        row = store.db.execute(
            "SELECT payload_json FROM evaluation_runs WHERE id=?", (result["evaluation_id"],)
        ).fetchone()
        payload = json.loads(row[0])
        assert payload["evaluator_version"] == "evaluation-v3"
        assert store.verify_integrity() == []
        print("Created synthetic pre-upgrade evaluation:", payload["evaluator_version"])
    finally:
        store.close()


def verify(path):
    store = Store(str(path), min_free_bytes=1, readonly=True)
    try:
        payload = json.loads(store.db.execute("SELECT payload_json FROM evaluation_runs").fetchone()[0])
        assert payload["evaluator_version"] == "evaluation-v3"
        assert store.verify_integrity() == []
        print("Upgraded reader verified original synthetic evaluation:", payload["evaluator_version"])
    finally:
        store.close()


if __name__ == "__main__":
    mode, path = sys.argv[1], Path(sys.argv[2]).resolve()
    {"create": create, "verify": verify}[mode](path)
