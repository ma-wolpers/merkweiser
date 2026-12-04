"""Tests für ``OpStore.read`` mit Stat-Memo (W11 P5, ``core/ops.py``)."""

from pathlib import Path

from merkweiser.core import ops
from merkweiser.core.appdata import open_vault_data
from merkweiser.core.fsops import FsOps
from merkweiser.core.ops import OpStore
from tests.fakes import FakeClock


def store(tmp_path: Path) -> OpStore:
    """Op-Store in synthetischen App-Daten."""
    root = tmp_path / "vault"
    root.mkdir()
    return OpStore(open_vault_data(tmp_path / "app", root), FakeClock(), FsOps())


def test_read_rereads_only_changed_files_and_returns_own_dicts(tmp_path: Path, monkeypatch) -> None:
    """Unverändert → kein Lesen; ``set_state`` (auch nach DONE) → neuer Stand; jeder Aufruf eigene Dicts."""
    st = store(tmp_path)
    op = st.create("write", {"pfad": "a.md"}, {})
    op.set_state("DONE")
    reads = []
    real_open = open
    monkeypatch.setattr(ops, "open", lambda path, *a, **k: (reads.append(path), real_open(path, *a, **k))[1],
                        raising=False)
    manifest, state = st.read(op.id)
    assert state["zustand"] == "DONE" and manifest["pfad"] == "a.md"
    before = len(reads)
    again = st.read(op.id)
    assert len(reads) == before and again == (manifest, state) and again[1] is not state
    again[1]["zustand"] = "KAPUTT"
    assert st.read(op.id)[1]["zustand"] == "DONE"
    op.set_state("DONE", rueckgaengig="erledigt")
    assert st.read(op.id)[1]["rueckgaengig"] == "erledigt" and st.is_final(op.id)
    op.release()


def test_deleted_ops_read_empty_and_are_forgotten(tmp_path: Path) -> None:
    """Gelöschte Op → leere Dicts; ``all_ids`` ohne Op-Ordner → leer."""
    st = store(tmp_path)
    assert st.all_ids() == []
    op = st.create("write", {}, {})
    [op_id] = st.all_ids()
    st.read(op_id)
    op.release()
    for path in sorted((st._dir / op_id).iterdir(), reverse=True):
        path.unlink()
    (st._dir / op_id).rmdir()
    assert st.read(op_id) == ({}, {}) and st.all_ids() == [] and not st._texts
