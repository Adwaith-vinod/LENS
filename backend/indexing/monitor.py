import os
import re
import time
import queue
import logging
import threading
from pathlib import Path
from datetime import datetime
from typing import List, Optional, Dict, Any, Tuple
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from backend.config.settings import config
from backend.discovery.file_filters import (
    is_supported_file,
    should_skip_directory,
    is_cloud_placeholder,
    is_eligible_image
)
from backend.discovery.scanner import get_file_metadata
from backend.indexing.indexer import get_indexer

logger = logging.getLogger(__name__)

TEMP_FILE_PATTERNS = [
    r'^\.~lock\.',
    r'^\~\$',
    r'\.crdownload$',
    r'\.part$',
    r'\.tmp$',
    r'\.download$',
    r'^thumbs\.db$'
]


def is_temp_file(path: Path) -> bool:
    name = path.name.lower()
    return any(re.search(pat, name) for pat in TEMP_FILE_PATTERNS)


def is_settled_file(path: Path, wait_sec: float = 1.5, max_retries: int = 3) -> bool:
    """Ensure file size and mtime are stable and file is readable before indexing."""
    if not path.exists():
        return False
    for _ in range(max_retries):
        try:
            stat1 = path.stat()
            time.sleep(wait_sec)
            if not path.exists():
                return False
            stat2 = path.stat()
            if stat1.st_size == stat2.st_size and stat1.st_mtime == stat2.st_mtime:
                with open(path, "rb") as f:
                    f.read(1024)
                return True
        except (OSError, PermissionError):
            time.sleep(0.5)
    return False


class LensChangeHandler(FileSystemEventHandler):
    """Event handler that pushes file changes to the watcher queue."""

    def __init__(self, watcher: "LensDirectoryWatcher"):
        super().__init__()
        self.watcher = watcher

    def on_modified(self, event):
        if not event.is_directory:
            p = Path(event.src_path)
            if not is_temp_file(p):
                self.watcher.queue_event(("create_or_modify", str(p.resolve())))

    def on_created(self, event):
        if not event.is_directory:
            p = Path(event.src_path)
            if not is_temp_file(p):
                self.watcher.queue_event(("create_or_modify", str(p.resolve())))

    def on_deleted(self, event):
        if not event.is_directory:
            p = Path(event.src_path)
            if not is_temp_file(p):
                self.watcher.queue_event(("delete", str(p.resolve())))

    def on_moved(self, event):
        if not event.is_directory:
            src = Path(event.src_path)
            dst = Path(event.dest_path)
            src_temp = is_temp_file(src)
            dst_temp = is_temp_file(dst)

            if src_temp and not dst_temp:
                # E.g. download finished: file.pdf.crdownload -> file.pdf
                self.watcher.queue_event(("create_or_modify", str(dst.resolve())))
            elif not src_temp and dst_temp:
                self.watcher.queue_event(("delete", str(src.resolve())))
            elif not src_temp and not dst_temp:
                self.watcher.queue_event(("move", str(src.resolve()), str(dst.resolve())))


class LensDirectoryWatcher:
    """
    Watches configured directories for file changes using watchdog.
    Processes events via a thread-safe queue and a single worker thread.
    """

    def __init__(self):
        self.observer: Optional[Observer] = None
        self.indexer = get_indexer()
        self.running = False
        self.queue: queue.Queue = queue.Queue()
        self.worker_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self.recently_added: List[Dict[str, Any]] = []
        self._recent_lock = threading.Lock()

    def queue_event(self, event: Tuple):
        self.queue.put(event)

    def start(self, directories: Optional[List[str]] = None):
        if self.running:
            return
        self._stop_event.clear()
        dirs = directories or config.included_directories
        self.observer = Observer()
        handler = LensChangeHandler(self)

        for d in dirs:
            p = Path(d)
            if p.exists() and p.is_dir():
                try:
                    self.observer.schedule(handler, str(p), recursive=True)
                    logger.info(f"Watching directory: {d}")
                except Exception as e:
                    logger.warning(f"Could not watch directory {d}: {e}")

        self.observer.start()
        self.running = True

        self.worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker_thread.start()
        logger.info("LensDirectoryWatcher started.")

    def stop(self):
        if self.running:
            self._stop_event.set()
            if self.observer:
                self.observer.stop()
                self.observer.join(timeout=3.0)
            self.running = False
            logger.info("LensDirectoryWatcher stopped.")

    def _worker_loop(self):
        while not self._stop_event.is_set():
            try:
                event = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue

            try:
                # Respect full-scan lock: do not run concurrently with full indexing
                while not self._stop_event.is_set():
                    status = self.indexer.progress.status
                    if status not in ["scanning", "indexing"]:
                        break
                    time.sleep(1.0)

                action = event[0]
                if action == "create_or_modify":
                    f_path = Path(event[1])
                    if not f_path.exists() or is_temp_file(f_path):
                        continue
                    if should_skip_directory(f_path.parent):
                        continue
                    if is_cloud_placeholder(f_path):
                        continue
                    if not is_supported_file(f_path):
                        continue

                    # Wait for settlement
                    if is_settled_file(f_path):
                        meta = get_file_metadata(f_path)
                        if meta:
                            logger.info(f"Watcher processing new/modified file: {f_path}")
                            self.indexer._process_single_file(meta)
                            self.indexer.vector_store.save()
                            self.indexer.visual_vector_store.save()
                            with self._recent_lock:
                                self.recently_added.insert(0, {
                                    "file_name": f_path.name,
                                    "file_path": str(f_path),
                                    "category": meta.get("category"),
                                    "timestamp": datetime.now().astimezone().isoformat()
                                })
                                self.recently_added = self.recently_added[:20]

                elif action == "delete":
                    del_path = event[1]
                    logger.info(f"Watcher processing deleted file: {del_path}")
                    removed_chunks, removed_img = self.indexer.db.delete_file(del_path)
                    if removed_chunks:
                        self.indexer.vector_store.remove_vectors(removed_chunks)
                    if removed_img:
                        self.indexer.visual_vector_store.remove_vectors([removed_img])
                    self.indexer.vector_store.save()
                    self.indexer.visual_vector_store.save()

                elif action == "move":
                    src_path = event[1]
                    dst_path = Path(event[2])
                    logger.info(f"Watcher processing moved file: {src_path} -> {dst_path}")
                    if dst_path.exists() and is_supported_file(dst_path):
                        meta = get_file_metadata(dst_path)
                        if meta:
                            updated = self.indexer.db.update_file_path(
                                old_path=src_path,
                                new_path=str(dst_path.resolve()),
                                new_name=meta["file_name"],
                                new_mtime=meta["modified_at"]
                            )
                            if not updated:
                                # Re-index as new
                                self.indexer._process_single_file(meta)
                                self.indexer.vector_store.save()
                                self.indexer.visual_vector_store.save()
                    else:
                        # Destination is not supported or missing: delete source
                        removed_chunks, removed_img = self.indexer.db.delete_file(src_path)
                        if removed_chunks:
                            self.indexer.vector_store.remove_vectors(removed_chunks)
                        if removed_img:
                            self.indexer.visual_vector_store.remove_vectors([removed_img])
                        self.indexer.vector_store.save()
                        self.indexer.visual_vector_store.save()

            except Exception as e:
                logger.warning(f"Error in watcher worker processing {event}: {e}")
            finally:
                self.queue.task_done()

    def get_status(self) -> Dict[str, Any]:
        with self._recent_lock:
            recent = list(self.recently_added)
        return {
            "enabled": bool(config.enable_watchdog),
            "running": self.running,
            "queue_length": self.queue.qsize(),
            "recently_added": recent
        }


_watcher_instance = None


def get_watcher() -> LensDirectoryWatcher:
    global _watcher_instance
    if _watcher_instance is None:
        _watcher_instance = LensDirectoryWatcher()
    return _watcher_instance
