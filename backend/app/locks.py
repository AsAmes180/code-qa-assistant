"""进程内互斥锁集合：同一项目的 git 同步全局串行。

管理端手动同步、后台定时同步、「去提问」自动同步共用同一把锁，
避免并行 fetch 同一个 mirror 互相踩踏或重复同步。
"""

import threading

# 项目 id → 锁 的注册表；_guard 只保护字典本身的读写（字典操作不是原子的复合操作）。
# 注意：锁是进程内的，多 worker/多实例部署时无效（需换 DB 行锁或 Redis 锁）。
_locks: dict[int, threading.Lock] = {}
_guard = threading.Lock()


# 取（或惰性创建）某项目的锁。同一 id 永远返回同一把锁，这是互斥生效的前提。
def project_lock(project_id: int) -> threading.Lock:
    with _guard:
        return _locks.setdefault(project_id, threading.Lock())
