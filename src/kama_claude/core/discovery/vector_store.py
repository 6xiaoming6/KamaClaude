from __future__ import annotations

import json
import math
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import closing, contextmanager
from importlib import import_module
from pathlib import Path

from kama_claude.core.discovery.model import digest
from kama_claude.core.discovery.store import CatalogError


# 拒绝零向量、非有限数值和错误维度，避免污染原生查询与迁移缓存。
def normalized(vector: list[float], dimension: int | None = None) -> list[float]:
    if not vector or (dimension is not None and len(vector) != dimension):
        raise ValueError("embedding dimension mismatch")
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in vector):
        raise ValueError("embedding contains invalid numbers")
    norm = math.hypot(*vector)
    if not norm or not math.isfinite(norm):
        raise ValueError("embedding has zero norm")
    return [value / norm for value in vector]


# sqlite-vec 读原生 float32 字节，缓存无需反复解析 JSON 数组。
def _pack(vector: list[float]) -> bytes:
    return struct.pack(f"{len(vector)}f", *vector)


class VectorIndex:
    # 每种嵌入模型及维度使用独立的向量表，切换模型后仍可复用旧缓存。
    def __init__(self, db: sqlite3.Connection, model_key: str, dimension: int) -> None:
        self._db = db
        self._key = model_key
        self._dimension = dimension
        self._table = f"tool_vec_{digest(model_key)}_{dimension}"
        db.execute(f"""CREATE VIRTUAL TABLE IF NOT EXISTS {self._table} USING vec0(
            text_hash TEXT PRIMARY KEY, embedding FLOAT[{dimension}] distance_metric=cosine
        )""")

    # 只批量检查键，已缓存的向量不再读回 Python。
    def missing(self, keys: set[str]) -> set[str]:
        present = self._db.execute(f"""
            SELECT text_hash FROM {self._table}
            WHERE text_hash IN (SELECT value FROM json_each(?))
        """, (json.dumps(sorted(keys)),))
        return keys - {row[0] for row in present}

    # 只在新表缺失时读取旧版 JSON 向量，有效缓存可直接迁移。
    def legacy_vectors(self, keys: set[str]) -> dict[str, list[float]]:
        if not keys or self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vectors'"
        ).fetchone() is None:
            return {}
        rows = self._db.execute("""
            SELECT text_hash, values_json FROM vectors WHERE model_key=?
            AND text_hash IN (SELECT value FROM json_each(?))
        """, (self._key, json.dumps(sorted(keys))))
        found = {}
        for key, value in rows:
            try:
                decoded = json.loads(value)
                if isinstance(decoded, list):
                    found[key] = normalized(decoded, self._dimension)
            except (ValueError, TypeError, OverflowError):
                continue  # 损坏的旧缓存交给嵌入模型重新生成。
        return found

    # 用事务提交整批向量；另一连接先写入同一键时继续复用。
    def save(self, vectors: dict[str, list[float]]) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.executemany(f"""
                INSERT INTO {self._table}(text_hash, embedding)
                SELECT ?, ? WHERE NOT EXISTS (
                    SELECT 1 FROM {self._table} WHERE text_hash=?
                )
            """, [(key, _pack(vector), key) for key, vector in vectors.items()])

    # 白名单先进入向量查询，再挑选近邻；保留边界并列项供上层稳定排序。
    def nearest(self, query: list[float], keys: set[str], limit: int) -> list[tuple[str, float]]:
        allowed = json.dumps(sorted(keys))
        vector = _pack(query)
        rows = self._db.execute(f"""
            SELECT text_hash, distance FROM {self._table}
            WHERE embedding MATCH ? AND k = ?
            AND text_hash IN (SELECT value FROM json_each(?))
            ORDER BY distance
        """, (vector, limit + 1, allowed)).fetchall()
        if len(rows) > limit and rows[-1][1] == rows[-2][1] and rows[-1][1] < 1:
            # 只在 Top-K 边界并列时取齐同分项，避免底层插入顺序影响结果。
            rows = self._db.execute(f"""
                SELECT text_hash, distance FROM (
                    SELECT text_hash, vec_distance_cosine(embedding, ?) AS distance
                    FROM {self._table} WHERE text_hash IN (SELECT value FROM json_each(?))
                ) WHERE distance <= ?
            """, (vector, allowed, rows[-1][1])).fetchall()
        else:
            rows = rows[:limit]
        return [(key, 1.0 - distance) for key, distance in rows if distance < 1.0]


# 每次搜索共用一次连接；扩展仅从已安装的包加载，随后关闭加载权限。
@contextmanager
def open_vector_index(path: Path, model_key: str, dimension: int) -> Iterator[VectorIndex]:
    try:
        sqlite_vec = import_module("sqlite_vec")
    except ModuleNotFoundError as exc:
        raise CatalogError("sqlite-vec is missing; install the retrieval extra") from exc
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=5)) as db:
            db.enable_load_extension(True)
            try:
                sqlite_vec.load(db)
            finally:
                db.enable_load_extension(False)
            yield VectorIndex(db, model_key, dimension)
    except (OSError, sqlite3.Error) as exc:
        raise CatalogError(f"cannot access SQLite vector index: {exc}") from exc
