"""定时同步调度器：后台线程按 system_settings 中的配置周期同步全部项目。

- 开关 / 间隔在「系统设置」页可调（auto_sync_enabled / auto_sync_interval_minutes）；
- 每分钟自检一次是否到达触发时间，同步动作复用 per-project 锁，
  与手动同步、「去提问」自动同步互斥；
- 运行结果写回 system_settings（auto_sync_last_run / auto_sync_last_result），
  供设置页展示。
"""

import json
import threading
from datetime import datetime, timedelta, timezone

from ..database import SessionLocal
from ..models import Project, SystemSetting
from ..settings_util import as_bool
from ..timeutil import utcnow
from . import git_service
from ..locks import project_lock

_thread: threading.Thread | None = None
_stop = threading.Event()
_check_interval_seconds = 60

# 设置页可直接展示的最近一次运行摘要（内存缓存，落库用于重启后回看）
last_run: dict = {"at": None, "total": 0, "ok": 0, "failed": 0, "results": []}


# 系统设置读写（KV 表）。全项目共用这两个函数，不要在别处直接查 system_settings，
# 否则默认值与键名容易写歪。
def get_setting(db, key: str, default: str = "") -> str:
    row = db.get(SystemSetting, key)
    return row.value if row else default


def set_setting(db, key: str, value: str, updated_by: int | None = None) -> None:
    row = db.get(SystemSetting, key)
    if row:
        row.value = value
        if updated_by is not None:
            row.updated_by = updated_by
    else:
        db.add(SystemSetting(key=key, value=value, updated_by=updated_by))
    db.commit()


# 统一成 naive UTC 再比较：SQLite 存回来的时间没有时区，直接和有 tz 的做减法会抛异常。
def _naive(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo is None else dt.astimezone(
        timezone.utc
    ).replace(tzinfo=None)


# 一次「到点判断」：开关开着、且距上次运行已满间隔，才真正跑同步。
# 间隔从设置里读（默认 30 分钟），改完立即生效，无需重启。
def _tick() -> None:
    db = SessionLocal()
    try:
        if not as_bool(get_setting(db, "auto_sync_enabled")):
            return
        try:
            interval = max(1, int(get_setting(db, "auto_sync_interval_minutes", "30")))
        except ValueError:
            interval = 30
        last = get_setting(db, "auto_sync_last_run", "")
        if last:
            try:
                elapsed = _naive(utcnow()) - _naive(datetime.fromisoformat(last))
                if elapsed < timedelta(minutes=interval):
                    return
            except ValueError:
                pass  # 时间格式坏了就当没跑过
        _run_all(db)
        set_setting(db, "auto_sync_last_run", _naive(utcnow()).isoformat())
    finally:
        db.close()


def _run_all(db) -> None:
    """同步全部项目（逐个、串行），结果写回设置与内存摘要。"""
    projects = db.query(Project).order_by(Project.id).all()
    results = []
    for p in projects:
        lock = project_lock(p.id)
        if not lock.acquire(blocking=False):
            results.append({"project_id": p.id, "name": p.name, "ok": None,
                            "message": "已有同步在进行，跳过"})
            continue
        try:
            ok, msg = git_service.sync_project(db, p, timeout=300)
            results.append({"project_id": p.id, "name": p.name, "ok": ok, "message": msg})
        except Exception as e:  # noqa: BLE001
            results.append({"project_id": p.id, "name": p.name, "ok": False,
                            "message": f"异常：{e}"})
        finally:
            lock.release()

    ok_n = sum(1 for r in results if r["ok"] is True)
    failed_n = sum(1 for r in results if r["ok"] is False)
    last_run.update({
        "at": _naive(utcnow()).isoformat(),
        "total": len(results), "ok": ok_n, "failed": failed_n,
        "results": results,
    })
    set_setting(db, "auto_sync_last_result", json.dumps(last_run, ensure_ascii=False))


# 启动/停止后台线程（lifespan 里成对调用）。daemon=True：进程退出时不会被这个线程拖住。
# _loop 内部吞掉所有异常——调度线程一旦死掉，定时同步就永久静默失效了。
def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="auto-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()


def _loop() -> None:
    while not _stop.wait(_check_interval_seconds):
        try:
            _tick()
        except Exception:  # noqa: BLE001
            # 调度线程绝不能死：任何异常都吞掉，下一轮再试
            pass


def trigger_once(db) -> dict:
    """管理端手动触发一轮全量同步（同步执行，供「立即同步」按钮）。"""
    _run_all(db)
    set_setting(db, "auto_sync_last_run", _naive(utcnow()).isoformat())
    return last_run
