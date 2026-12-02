"""Tests del índice de revisión deduplicado."""
from __future__ import annotations

import json

from motor.core.review_store import ReviewStore


def _emb(v):
    return list(v)


def test_same_embedding_is_one_card(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    for i in range(100):
        item, action = st.upsert({
            "local_id": 1, "camera_id": "17", "file": f"cam/17/f{i}.jpg",
            "ts": 1000.0 + i, "quality": 0.5, "embedding": _emb([1, 0, 0]),
        })
    assert len(st.all_items()) == 1
    assert item.appearances == 100
    assert action in ("created", "updated")


def test_orthogonal_embeddings_are_two_cards(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
               "ts": 1.0, "embedding": _emb([1, 0, 0])})
    st.upsert({"local_id": 1, "camera_id": "17", "file": "b.jpg",
               "ts": 2.0, "embedding": _emb([0, 1, 0])})
    assert len(st.all_items()) == 2


def test_better_quality_replaces_best_and_keeps_history(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    st.upsert({"local_id": 1, "camera_id": "17", "file": "low.jpg",
               "ts": 1.0, "quality": 0.2, "embedding": _emb([1, 0, 0])})
    item, _ = st.upsert({"local_id": 1, "camera_id": "17", "file": "high.jpg",
                         "ts": 2.0, "quality": 0.9, "embedding": _emb([1, 0, 0])})
    assert item.best_file == "high.jpg"
    assert item.best_quality == 0.9
    assert item.history and item.history[-1]["file"] == "low.jpg"
    assert len(item.files) == 2


def test_persistence_reload(tmp_path):
    path = str(tmp_path / "r.json")
    st = ReviewStore(path)
    st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
               "ts": 1.0, "embedding": _emb([1, 0, 0])})
    st2 = ReviewStore(path)
    assert len(st2.all_items()) == 1
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh)["version"] == 1


def test_transitions_and_by_file(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    item, _ = st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
                         "ts": 1.0, "embedding": _emb([1, 0, 0])})
    assert st.resolve(item.review_id, "P1") is True
    assert st.get(item.review_id).state == "assigned"
    assert st.get(item.review_id).person_id == "P1"


def test_resolve_by_file(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    item, _ = st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
                         "ts": 1.0, "embedding": _emb([1, 0, 0])})
    assert st.resolve_by_file(1, "17", "a.jpg", state="discarded") is True
    assert st.get(item.review_id).state == "discarded"


def test_pin_blocks_expiry(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"), retention_days=7)
    item, _ = st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
                         "ts": 1.0, "embedding": _emb([1, 0, 0])})
    st.set_pinned(item.review_id, True)
    assert st.expire(now=1.0 + 8 * 86400) == 0
    st.set_pinned(item.review_id, False)
    assert st.expire(now=1.0 + 8 * 86400) == 1
    assert st.get(item.review_id).state == "expired"


def test_stats(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
               "ts": 1.0, "embedding": _emb([1, 0, 0])})
    st.upsert({"local_id": 1, "camera_id": "17", "file": "b.jpg",
               "ts": 2.0, "embedding": _emb([1, 0, 0])})
    st.upsert({"local_id": 1, "camera_id": "18", "file": "c.jpg",
               "ts": 3.0, "embedding": _emb([0, 1, 0])})
    st_stats = st.stats(1)
    assert st_stats["items"] == 2
    assert st_stats["by_state"]["pending"] == 2
    assert st_stats["appearances"] == 3


def test_list_pending_sorted_desc(tmp_path):
    st = ReviewStore(str(tmp_path / "r.json"))
    st.upsert({"local_id": 1, "camera_id": "17", "file": "a.jpg",
               "ts": 1.0, "embedding": _emb([1, 0, 0])})
    st.upsert({"local_id": 1, "camera_id": "17", "file": "b.jpg",
               "ts": 9.0, "embedding": _emb([0, 1, 0])})
    items = st.list_pending(1)
    assert [i.last_seen for i in items] == sorted([i.last_seen for i in items], reverse=True)
