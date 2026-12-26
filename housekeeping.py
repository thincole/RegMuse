"""Tu dong don dep log, anh loi va session state cu de thu muc logs khong phinh to."""
from __future__ import annotations

import os
import time

from config import Config


def _prune_files(
    entries: list[tuple[float, int, str]],
    *,
    cutoff_ts: float,
    min_keep: int = 0,
    max_keep: int | None = None,
) -> tuple[int, int]:
    """Xoa file cu hon cutoff_ts (giu it nhat min_keep file moi nhat, toi da max_keep file)."""
    entries.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    freed = 0
    for idx, (mtime, size, path) in enumerate(entries):
        over_cap = max_keep is not None and idx >= max_keep
        too_old = idx >= min_keep and mtime < cutoff_ts
        if not (over_cap or too_old):
            continue
        try:
            os.remove(path)
            removed += 1
            freed += size
        except OSError:
            continue
    return removed, freed


def _collect_files(folder: str, *, prefix: str = "", suffix: str = "") -> list[tuple[float, int, str]]:
    if not os.path.isdir(folder):
        return []
    out: list[tuple[float, int, str]] = []
    try:
        with os.scandir(folder) as it:
            for ent in it:
                try:
                    if not ent.is_file(follow_symlinks=False):
                        continue
                    name = ent.name.lower()
                    if prefix and not name.startswith(prefix):
                        continue
                    if suffix and not name.endswith(suffix):
                        continue
                    st = ent.stat(follow_symlinks=False)
                    out.append((st.st_mtime, st.st_size, ent.path))
                except OSError:
                    continue
    except OSError:
        return []
    return out


def cleanup_runtime_artifacts(
    cfg: Config,
    *,
    log_days: float = 7.0,
    min_keep_logs: int = 10,
    shot_days: float = 3.0,
    max_keep_shots: int = 50,
    state_days: float = 7.0,
) -> dict[str, int]:
    """Don logs/run_*.log, logs/shots/* va logs/states/*.json cu. Khong dung toi file backup JSONL."""
    now = time.time()
    logs_dir = cfg.abs(cfg.logs_dir or "logs")

    rm_logs, b_logs = _prune_files(
        _collect_files(logs_dir, prefix="run_", suffix=".log"),
        cutoff_ts=now - log_days * 86400.0,
        min_keep=min_keep_logs,
    )
    rm_shots, b_shots = _prune_files(
        _collect_files(os.path.join(logs_dir, "shots")),
        cutoff_ts=now - shot_days * 86400.0,
        max_keep=max_keep_shots,
    )
    rm_states, b_states = _prune_files(
        _collect_files(os.path.join(logs_dir, "states"), suffix=".json"),
        cutoff_ts=now - state_days * 86400.0,
    )
    return {
        "logs": rm_logs,
        "shots": rm_shots,
        "states": rm_states,
        "bytes_freed": b_logs + b_shots + b_states,
    }


def format_cleanup_summary(result: dict[str, int]) -> str:
    total = int(result.get("logs", 0)) + int(result.get("shots", 0)) + int(result.get("states", 0))
    if total <= 0:
        return ""
    parts: list[str] = []
    if result.get("logs"):
        parts.append(f"{result['logs']} log cũ")
    if result.get("shots"):
        parts.append(f"{result['shots']} ảnh lỗi")
    if result.get("states"):
        parts.append(f"{result['states']} session cũ")
    mb = result.get("bytes_freed", 0) / (1024 * 1024)
    return f"[DỌN RÁC] Đã xóa {', '.join(parts)} (~{mb:.2f} MB)."
