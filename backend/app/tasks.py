"""任务队列：分析任务的执行通道抽象。

- TASK_QUEUE=inline（默认）：沿用 BackgroundTasks / 进程内执行，
  本地开发与单机部署零依赖；
- TASK_QUEUE=celery：通过 Celery + Redis 投递，支持多 worker 横向扩容。
  worker 启动命令：`celery -A app.tasks worker --loglevel=info`。
"""

from .config import settings

# 按配置决定是否初始化 Celery；inline 模式下 celery 依赖完全不会被导入。
# 注意：分析任务的 SSE 事件总线仍在进程内存中，所以即便上了 Celery，
# 多 worker 也要求「产生事件的 worker 与推流的请求落在同一进程」，否则前端收不到进度。
celery_app = None
if settings.TASK_QUEUE == "celery":
    from celery import Celery

    celery_app = Celery("codeqa", broker=settings.REDIS_URL, backend=settings.REDIS_URL)
    celery_app.conf.update(
        task_track_started=True,
        broker_connection_retry_on_startup=True,
        # 分析任务不能重入：同一轮分析失败后由用户显式「重试」，不做自动重试
        task_acks_late=False,
    )

    @celery_app.task(name="analysis.run")
    def run_analysis_task(question_id: int):
        from .routers.questions import _run_analysis

        _run_analysis(question_id)

    @celery_app.task(name="testrun.run")
    def run_testrun_task(run_id: int):
        from .services.test_runner import execute_run

        execute_run(run_id)


# 唯一的任务投递入口：路由只调它，不关心底层是线程池还是 Celery。
# 新增任务类型时照这个模式扩（参数只传 id，执行时自己开 Session 查库）。
def enqueue_analysis(question_id: int, background=None) -> None:
    """投递一个分析任务。

    inline 模式必须有 background（FastAPI BackgroundTasks）；
    celery 模式投递到 Redis 队列，由 worker 消费。
    """
    if settings.TASK_QUEUE == "celery" and celery_app is not None:
        run_analysis_task.delay(question_id)
        return
    if background is not None:
        from .routers.questions import _run_analysis

        background.add_task(_run_analysis, question_id)
        return
    raise RuntimeError("inline 队列模式需要传入 background 任务句柄")


def enqueue_testrun(run_id: int, background=None) -> None:
    """投递测试集跑批任务（语义同 enqueue_analysis：inline 需 background）。"""
    if settings.TASK_QUEUE == "celery" and celery_app is not None:
        run_testrun_task.delay(run_id)
        return
    if background is not None:
        from .services.test_runner import execute_run

        background.add_task(execute_run, run_id)
        return
    raise RuntimeError("inline 队列模式需要传入 background 任务句柄")
