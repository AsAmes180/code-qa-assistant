"""语义索引（分支级）：构建（后台线程）与检索（numpy 余弦）。

- 索引按 (project_id, branch, commit) 组织：同一项目的每个分支各自一份
  索引（index_states 表记录状态），满足「不同工程人员对不同发行分支
  并行提问」的场景；commit 取分支 head，与会话冻结 base_commit 的
  可复现性约定一致；
- 向量复用跨分支生效：重建时按内容哈希载入整个项目中「已标记为当前编码口径」
  的分支的旧向量（逐分支查 index_states.stats.dense_schema），
  发行分支间代码重合度高，新分支首建基本只对差异块调 embedding；
- 每项目最多保留 N 份分支索引（index_max_branches_per_project，默认 3），
  超出按 last_used_at 淘汰最久未用的；
- 全局构建并发闸门（index_build_concurrency，默认 1 = 所有构建任务串行）：
  手动重建 / 自动索引 / 提问触发的构建任务共用一个队列，避免部分 embedding
  服务商并发上限过低时多任务同时打请求导致失败；
- 检索当前实现为 SQLite 全量载入 + numpy 余弦；PostgreSQL 部署时可替换为
  pgvector（接口不变，见 semantic_search 的 VectorStore 注释）；
- 索引状态一律以 index_states 为准，projects 表上的 index_* 字段不再维护。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import traceback

import numpy as np
from sqlalchemy.orm import Session

from ..config import settings
from ..database import SessionLocal
from ..locks import project_lock
from ..models import CodeChunk, CodeSymbol, IndexState, Project, User
from ..settings_util import as_bool
from ..timeutil import utcnow
from . import (code_parser, embedding_service, git_service, lexical_service,
               usage_ledger, vector_store)

# 混合检索开关：默认开。词法向量随索引一起构建，检索时 dense + BM25 两路
# RRF 融合；关掉则只用 dense（用于 A/B 对照与线上问题的快速切回）。
HYBRID_ENABLED_DEFAULT = "1"
from .sanitize import sanitize_error
from .scheduler import get_setting

# dense 向量的「编码口径」标记，记进 IndexState.stats.dense_schema。
# 换了编码方式旧向量必须全量重算——复用哈希键是 content，与编码口径无关，
# 不标记就会把旧口径向量静默复用，改了等于没改。换 embedding 模型有维度与
# 模型名可校验，而口径变化两者都不变，只能靠这个标记识别。
DENSE_SCHEMA = "content-v1"

MAX_CHUNKS = code_parser.MAX_TOTAL_CHUNKS

# 每个分支一把构建锁：手动重建 / 定时自动索引 / 同步钩子 / 提问触发互斥
_index_locks: dict[tuple[int, str], threading.Lock] = {}
_locks_guard = threading.Lock()


# 取某分支的构建锁。按 (project, branch) 而不是按项目——这是分支级索引的前提：
# 同一项目的不同分支可以并行构建，同一分支的重复触发才互斥。
def index_lock(project_id: int, branch: str) -> threading.Lock:
    key = (project_id, branch)
    with _locks_guard:
        if key not in _index_locks:
            _index_locks[key] = threading.Lock()
        return _index_locks[key]


# 读该分支的索引状态行；从未构建过返回 None（注意与「status 为空串」区分）。
def get_state(db: Session, project_id: int, branch: str) -> IndexState | None:
    return (
        db.query(IndexState)
        .filter_by(project_id=project_id, branch=branch)
        .first()
    )


# 写状态：不存在就建行，存在就按字段更新，并立即 commit。
# 为什么每次都 commit：状态是给前端轮询看的，必须立刻对其他连接可见；
# 另外构建过程很长，长时间不提交会让 SQLite 持有写锁影响其它请求。
def _upsert_state(db: Session, project_id: int, branch: str, **fields) -> IndexState:
    st = get_state(db, project_id, branch)
    if st is None:
        st = IndexState(project_id=project_id, branch=branch)
        db.add(st)
    for k, v in fields.items():
        setattr(st, k, v)
    db.commit()
    return st


def touch_state(db: Session, project_id: int, branch: str) -> None:
    """语义检索命中后更新 LRU 时间戳（失败不打扰调用方）。"""
    try:
        st = get_state(db, project_id, branch)
        if st:
            st.last_used_at = utcnow()
            db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


def hybrid_enabled(db: Session) -> bool:
    """混合检索开关（系统设置 hybrid_search，默认开）。

    关掉后检索回到纯 dense，用于 A/B 对照与线上出问题时的快速切回：
    新机制必须留一个一键关掉的口子，否则出问题只能改代码重新发版。
    """
    try:
        return get_setting(db, "hybrid_search", HYBRID_ENABLED_DEFAULT) in (
            "1", "true", "True")
    except Exception:  # noqa: BLE001 —— 设置读失败按默认开处理
        return True


def max_branches(db: Session) -> int:
    """每项目保留的分支索引上限（系统设置，1~10，默认 3）。"""
    try:
        return max(1, min(10, int(get_setting(
            db, "index_max_branches_per_project", "3"))))
    except (TypeError, ValueError):
        return 3


MAX_BUILD_CONCURRENCY = 8


def build_concurrency(db: Session) -> int:
    """全局同时进行的索引构建任务数上限（系统设置，1~8，默认 1 = 串行）。"""
    try:
        return max(1, min(MAX_BUILD_CONCURRENCY, int(get_setting(
            db, "index_build_concurrency", "1"))))
    except (TypeError, ValueError):
        return 1


logger = logging.getLogger(__name__)


class _BuildGate:
    """动态并发闸门：限制同时在跑的构建任务数，上限可随系统设置实时变化。

    acquire 时以「当前设置值」做判断，等待采用带超时的轮询——管理员把并发数
    调大后，排队中的任务无需重启即可继续推进。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0

    def acquire(self, limit: int) -> None:
        with self._cond:
            while self._active >= max(1, limit):
                self._cond.wait(timeout=2.0)
            self._active += 1

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()


_build_gate = _BuildGate()


def _evict_lru(db: Session, project_id: int, keep_branch: str) -> int:
    """构建成功后执行：超出上限时淘汰最久未用的分支索引。返回淘汰数。"""
    cap = max_branches(db)
    states = (
        db.query(IndexState)
        .filter_by(project_id=project_id)
        .order_by(IndexState.last_used_at.asc().nullsfirst())
        .all()
    )
    # 排序用 last_used_at 升序且 NULL 优先：从未被检索过的分支最该被淘汰。
    # 注意排除 keep_branch——刚建好的索引不能被自己淘汰掉。
    # 排序用 last_used_at 升序且 NULL 优先：从未被检索过的分支最该被淘汰。
    # 注意排除 keep_branch——刚建好的索引不能被自己淘汰掉。
    # 刚构建完成的分支视为最新使用
    for st in states:
        if st.branch == keep_branch:
            st.last_used_at = utcnow()
    db.commit()
    evictable = [st for st in states if st.branch != keep_branch]
    n = 0
    while len(evictable) + 1 > cap and evictable:
        victim = evictable.pop(0)  # 排序后最靠前 = 最久未用
        db.query(CodeChunk).filter_by(
            project_id=project_id, branch=victim.branch).delete()
        db.query(CodeSymbol).filter_by(
            project_id=project_id, branch=victim.branch).delete()
        db.delete(victim)
        db.commit()
        n += 1
    return n


def auto_index_enabled(db: Session) -> bool:
    return as_bool(get_setting(db, "auto_index_enabled"))


def _sync_before_manual_build(db, project, branch: str) -> str:
    """手动重建前先同步镜像仓库，返回提示语（空串 = 无需提示）。

    为什么手动要同步、自动不用：部署目录的 git pull 与应用内镜像是两条独立链路，
    只重建不同步会在旧代码上重建出「自洽但过期」的索引；而 auto（提问触发）上游
    刚做过 ensure-sync、sync（同步钩子）本来就刚同步完，不需要再来一次。
    同步失败不阻断构建——按现有镜像继续，把原因带回界面。
    """
    project_id = project.id
    plock = project_lock(project_id)
    if not plock.acquire(timeout=settings.GIT_TIMEOUT + 5):
        return "构建前镜像同步被占用（其他同步进行中），按现有镜像继续"
    try:
        ok, msg = git_service.sync_project(db, project, auto_index=False)
        if ok:
            return ""
        return f"构建前镜像同步失败，按现有镜像继续：{msg}"
    except Exception as e:  # noqa: BLE001
        return f"构建前镜像同步异常，按现有镜像继续：{e}"
    finally:
        plock.release()


def _load_reusable_vectors(db, project_id: int, es,
                           schema_ok_branches: set[str]):
    """载入可复用的旧向量与词法向量，返回 (prev_vec, prev_lex)。

    跨分支复用是成本核心：发行分支之间代码重合度高，新分支首建或分支推进重建
    都只需对差异块调 embedding；上次中断写入的半成品也在其中，这是断点续建的基础。

    排除规则：只取 schema_ok_branches 里（stats.dense_schema 为当前口径）分支
    的向量——哈希键只认 content，分不清向量是哪种编码口径，没标记或标记过期
    的分支一条都不能混进来（改了编码却用旧向量，等于没改且不报错）。模型/
    维度不一致的同样不复用（换了模型必须全量重算）。词法向量本可复用，但为免
    两套集合口径不一致，一并重算（本地计算，零 API 成本）。
    """
    prev_vec: dict[str, bytes] = {}
    prev_lex: dict[str, str] = {}
    if not schema_ok_branches:
        return prev_vec, prev_lex
    for content, emb, model, dim, lexical, branch in (
        db.query(CodeChunk.content, CodeChunk.embedding,
                 CodeChunk.model, CodeChunk.dim, CodeChunk.lexical,
                 CodeChunk.branch)
        .filter_by(project_id=project_id).all()
    ):
        if branch not in schema_ok_branches:
            continue
        if model != es.model or not emb:
            continue
        if es.dim and dim and dim != es.dim:
            continue
        # 哈希键刻意用 content：库里存的就是 content，重建时读出来算的哈希
        # 必须与入库时同一口径，否则复用率归零。
        sha = hashlib.sha1(content.encode("utf-8")).hexdigest()
        prev_vec.setdefault(sha, emb)
        prev_lex.setdefault(sha, lexical or "")
    return prev_vec, prev_lex


def _clear_branch_index(db, project_id: int, branch: str) -> None:
    """清掉本分支的旧索引行（其它分支不受影响——分支级共存的关键）。"""
    db.query(CodeChunk).filter_by(project_id=project_id, branch=branch).delete()
    db.query(CodeSymbol).filter_by(project_id=project_id, branch=branch).delete()
    db.commit()


def build_index(project_id: int, branch: str | None = None,
                force: bool = False,
                trigger: str = "manual",
                trigger_user_id: int | None = None) -> dict:
    """同步构建单个分支的索引（调用方须持有 index_lock 或已在独立线程）。

    trigger: manual=管理员手动 / auto=提问触发自动索引 / sync=同步后自动索引，
    仅用于用量台账的触发方式留痕；trigger_user_id 是触发人（系统触发为 None）。

    返回 {"ok": bool, "message": str, "stats": dict?}。
    """
    db = SessionLocal()
    # 向量用量累计：构建失败前的已完成批次也真实消耗了 token，失败路径同样记账
    emb_usage = {"prompt": 0, "completion": 0}
    es = None
    project_name = ""
    trigger_username = ""
    done = 0  # 已向量化块数（失败路径也要用，提前归零防未绑定）

    def _acc_usage(u) -> None:
        if not u:
            return
        emb_usage["prompt"] += int(getattr(u, "prompt_tokens", 0) or 0)
        emb_usage["completion"] += int(getattr(u, "completion_tokens", 0) or 0)

    def _record_build_usage(status: str, chunks_done: int) -> None:
        """构建用量落账（独立事务，失败只打日志）。成功/失败都记。"""
        if emb_usage["prompt"] or emb_usage["completion"]:
            usage_ledger.record_embedding(
                detail="build", user_id=trigger_user_id,
                username=trigger_username, model_name=es.model if es else "",
                prompt=emb_usage["prompt"],
                completion=emb_usage["completion"],
                status=status, project_id=project_id, project_name=project_name,
                items=chunks_done)

    try:
        project = db.get(Project, project_id)
        if not project:
            return {"ok": False, "message": "项目不存在"}
        project_name = project.name
        branch = branch or project.default_branch
        # 触发人名快照：账号之后被删，台账里的归属人显示不受影响
        if trigger_user_id:
            tu = db.get(User, trigger_user_id)
            trigger_username = tu.username if tu else ""
        # 手动重建前先同步镜像仓库。部署目录的 git pull 与应用内镜像
        # 是两条独立链路——只重建不同步，会在旧代码上重建出「自洽但过期」的索引
        # （只重建不同步的典型后果：新文件已入库，检索却仍命中不到）。
        # 自动触发不重复同步：auto（提问触发）上游刚做过 ensure-sync，
        # sync（同步钩子触发）本来就刚同步完。失败不阻断构建，写日志 +
        # 记进 stats 供界面展示，按现有镜像继续。
        sync_note = ""
        if trigger == "manual":
            sync_note = _sync_before_manual_build(db, project, branch)
            if sync_note:
                logging.getLogger(__name__).warning(
                    "build_index p%s/%s: %s", project_id, branch, sync_note)

        head = git_service.branch_head_commit(project, branch)
        if not head:
            # 必须落状态：否则 start_build 已写入的 running/queued 会永远停在
            # 「排队等待中」（真实事故：镜像仓库损坏导致 rev-parse 失败，
            # 界面上四个分支卡「构建中/排队」数小时且无任何报错）。
            msg = f"分支 {branch} 不存在或仓库尚未同步"
            _upsert_state(db, project_id, branch, status="error", error=msg)
            return {"ok": False, "message": msg}

        # 仅当「状态 ok 且 commit 一致」才跳过：区分上次中断留下的半成品索引
        state = get_state(db, project_id, branch)
        # dense 编码口径（目标分支自身）：本分支旧索引没有 dense_schema 标记，
        # 或标记不是当前版本 → 本分支旧向量一条都不能复用，即使 commit 没变也
        # 要重建。哈希键只认 content，分不清向量是哪种编码口径；必须在「已有
        # 索引就跳过」之前判定，否则旧口径向量会被静默沿用。
        old_stats = {}
        if state and state.stats:
            try:
                old_stats = json.loads(state.stats)
            except (ValueError, TypeError):
                old_stats = {}
        target_schema_ok = old_stats.get("dense_schema", "") == DENSE_SCHEMA
        # 复用池口径（逐分支判定）：只把 stats.dense_schema 为当前口径的分支
        # 的向量纳入复用池。不能拿目标分支自己的标记一刀切——新分支首建时
        # 没有 state，标记天然为空，一刀切会连其他分支现成的向量一起禁掉
        # （实测：release/1.0 首建与 main 重合 821/1006 块却零复用，全量
        # 计费 25.6 万 token）。
        schema_ok_branches: set[str] = set()
        for st in db.query(IndexState).filter_by(project_id=project_id).all():
            try:
                st_stats = json.loads(st.stats) if st.stats else {}
            except (ValueError, TypeError):
                st_stats = {}
            if st_stats.get("dense_schema", "") == DENSE_SCHEMA:
                schema_ok_branches.add(st.branch)
        if (not force and state and state.status == "ok"
                and state.commit == head and target_schema_ok):
            has_rows = (
                db.query(CodeChunk.id)
                .filter_by(project_id=project_id, branch=branch, commit=head)
                .first()
            )
            if has_rows:
                return {"ok": True, "message": "该分支的此 commit 已有索引，无需重建"}

        # embedding 未配置就直接失败：没有向量模型，索引无从谈起。
        # 这里也顺手把 commit 写进状态行，便于界面展示「这份索引对应哪个提交」。
        es = embedding_service.get_embedding_settings(db)
        if es is None:
            _upsert_state(db, project_id, branch, status="error", commit=head,
                          error="语义检索未启用或 embedding 配置不完整")
            return {"ok": False, "message": "语义检索未启用或 embedding 配置不完整"}

        _upsert_state(db, project_id, branch, status="running", commit=head,
                      error="", stats=json.dumps(
                          {"stage": "parsing",
                           # 本分支旧索引行还没清，口径标记保持原样（见 start_build 注释）
                           "dense_schema": old_stats.get("dense_schema", ""),
                           **({"sync_note": sync_note} if sync_note else {})},
                          ensure_ascii=False))

        root = git_service.prepare_worktree(project, head)
        try:
            symbols, chunks = code_parser.extract_all(root)
            if not chunks:
                _upsert_state(db, project_id, branch, status="error",
                              error="仓库内没有可索引的代码文件")
                return {"ok": False, "message": "仓库内没有可索引的代码文件"}

            total = len(chunks)
            n_files = len({c["file"] for c in chunks})

            # 1) 先载入可复用向量（同项目**所有已标记为当前口径的分支**、
            #    同模型同维度、按内容哈希）。
            #    跨分支复用是本方案的成本核心：发行分支间代码重合度高，
            #    新分支首建 / 分支推进重建都只对差异块调 embedding；
            #    上次中断写入的半成品也在其中 —— 这是断点续建的关键。
            _upsert_state(db, project_id, branch, stats=json.dumps(
                {"stage": "reuse", "total": total,
                 # 同上：还没清库，口径标记保持原样
                 "dense_schema": old_stats.get("dense_schema", "")},
                ensure_ascii=False))
            prev_vec, prev_lex = _load_reusable_vectors(
                db, project_id, es, schema_ok_branches)

            # 2) 清掉本分支旧索引行（复用向量已进内存，不会丢）
            _clear_branch_index(db, project_id, branch)

            done = 0
            reused_n = 0
            cur_dim = es.dim or 0
            batch_size = max(1, es.batch_size)
            concurrency = max(1, es.concurrency)
            # 落库粒度：至少 200 块，且要够喂满并发（否则并发形同虚设），
            # 上限 2000 块以控制中断时的重复计算量。
            embed_group = max(200, min(2000, batch_size * concurrency))

            # 刷新进度：把 stage/total/done/reused 写进 stats，前端轮询据此算百分比。
            # stage 的取值演进：parsing → reuse → embedding →（完成时整行置 ok）。
            def _flush(stage: str = "embedding") -> None:
                # 这里只会在 _clear_branch_index 之后被调用：本分支表里已只剩
                # 当前口径的行，所以可以放心把标记推进到 DENSE_SCHEMA——
                # 中途崩溃留下的半成品，下次构建据此判定「口径未变」走断点续建
                _upsert_state(db, project_id, branch, stats=json.dumps({
                    "stage": stage, "total": total, "done": done,
                    "reused": reused_n, "chunks": total,
                    "batch": batch_size, "concurrency": concurrency,
                    "dense_schema": DENSE_SCHEMA,
                }, ensure_ascii=False))

            def _insert(idxs: list[int], vecs: list, dim: int) -> None:
                objs = []
                for i, v in zip(idxs, vecs):
                    c = chunks[i]
                    # 词法稀疏向量与 dense 同批落库，用带结构头的 embed_text 构建
                    # ——元信息（文件路径/类名/符号）只进词法通道，dense 用纯正文。
                    lexical = c.get("lexical_reuse") or json.dumps(
                        lexical_service.build_lexical_vector(
                            c.get("embed_text", c["content"])),
                        ensure_ascii=False)
                    obj = CodeChunk(
                        project_id=project_id, branch=branch, commit=head,
                        file=c["file"], line_start=c["line_start"],
                        line_end=c["line_end"], symbol=c.get("symbol", ""),
                        kind=c.get("kind", "window"), content=c["content"],
                        embedding=np.asarray(v, dtype=np.float32).tobytes(),
                        lexical=lexical, dim=dim, model=es.model,
                    )
                    db.add(obj)
                    objs.append(obj)
                # pgvector 可用时同步写一份检索用向量（SQLite 下自动跳过）。
                # 必须先 flush 拿到自增 id，chunk_id 是向量表的主键。
                db.flush()
                vector_store.insert_chunks(
                    db, project_id=project_id, branch=branch, commit=head,
                    model=es.model,
                    items=[(o.id, v) for o, v in zip(objs, vecs)],
                )

            # 3) 划分「复用块」与「待向量化块」
            reuse_idx: list[int] = []
            need_idx: list[int] = []
            for i, c in enumerate(chunks):
                sha = hashlib.sha1(c["content"].encode("utf-8")).hexdigest()
                (reuse_idx if sha in prev_vec else need_idx).append(i)
            reused_n = len(reuse_idx)

            # 4) 复用块直接落库（零 API 成本，且中断后已算的向量不丢）
            for k in range(0, len(reuse_idx), 500):
                part = reuse_idx[k:k + 500]
                vecs = []
                for i in part:
                    sha = hashlib.sha1(
                        chunks[i]["content"].encode("utf-8")).hexdigest()
                    raw = prev_vec[sha]
                    if not cur_dim:
                        cur_dim = len(raw) // 4
                    vecs.append(np.frombuffer(raw, dtype=np.float32))
                    # 词法向量跟着 dense 一起复用：代码没变就不重算。
                    # 旧索引的 lexical 为空串时，这些块本次只走 dense；
                    # 强制重建一次即可全部补齐。
                    if prev_lex.get(sha):
                        chunks[i]["lexical_reuse"] = prev_lex[sha]
                _insert(part, vecs, cur_dim or 1)
                db.commit()
                done += len(part)
                _flush()

            # 5) 待向量化块：按批算完即落库（断点续建的基础）。
            #    批内再按 embedding_batch_size / embedding_concurrency 切分并发。
            if need_idx:
                _flush()
                try:
                    for k in range(0, len(need_idx), embed_group):
                        part = need_idx[k:k + embed_group]
                        vecs = embedding_service.embed_texts(
                            es,
                            # dense 用纯正文编码：结构头只喂词法通道。
                            # 结构头与纯中文提问文体不一致，会稀释语义相似度；
                            # 文件名/符号名的精确匹配已由 BM25 负责，不必重复。
                            [chunks[i]["content"] for i in part],
                            usage_cb=_acc_usage,
                        )
                        if not cur_dim and vecs:
                            cur_dim = len(vecs[0])
                        _insert(part, vecs, cur_dim or 1)
                        db.commit()
                        done += len(part)
                        _flush()
                except Exception as e:  # noqa: BLE001

                    raise RuntimeError(
                        f"向量化失败（已完成 {done}/{total} 块，已保存，"
                        f"重新构建会从断点继续；当前批大小 {batch_size}、"
                        f"并发 {concurrency}）："
                        + sanitize_error(str(e), 300)
                    ) from e

            # 6) 符号表 + 收尾（压缩/生成代码里会出现同名同位置的重复符号，去重）
            # 符号去重：压缩/生成的前端代码里常出现同名同起始行的重复定义，
            # 而 code_symbols 有 (project, commit, file, name, line_start) 唯一键，不先去重会冲突。
            seen_sym: set[tuple] = set()
            for s in symbols:
                key = (s.file, s.name, s.line_start)
                if key in seen_sym:
                    continue
                seen_sym.add(key)
                db.add(CodeSymbol(
                    project_id=project_id, branch=branch, commit=head,
                    file=s.file, name=s.name, kind=s.kind,
                    line_start=s.line_start, line_end=s.line_end,
                ))
            stats = {
                "files": n_files, "chunks": total,
                "symbols": len(symbols), "dim": cur_dim, "model": es.model,
                "reused": reused_n,
                "batch": batch_size, "concurrency": concurrency,
                # 口径标记：下次构建据此判断旧向量能否复用（换模型/换口径
                # 都必须全量重算）。写在这里，下次开头读 state.stats 取到。
                "dense_schema": DENSE_SCHEMA,
            }
            _upsert_state(db, project_id, branch, status="ok", commit=head,
                          error="", stats=json.dumps(stats, ensure_ascii=False),
                          indexed_at=utcnow())
            # 超出每项目分支索引上限时淘汰最久未用的
            try:
                evicted = _evict_lru(db, project_id, keep_branch=branch)
                if evicted:
                    stats["evicted"] = evicted
            except Exception:  # noqa: BLE001
                pass
            # 本次构建的向量用量落账（独立事务）：复用的块零成本，只记真实调用
            _record_build_usage("ok", done)
            return {"ok": True, "message": "索引构建完成", "stats": stats}
        finally:
            try:
                git_service.cleanup_worktree(project, root)
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        # 失败前已完成批次的向量消耗照记账——token 花出去了，账不能跟着失败消失
        try:
            _record_build_usage("failed", done)
        except Exception:  # noqa: BLE001
            pass
        try:
            db.rollback()
            if branch:
                # 落库的错误文本会显示在管理页，先脱敏（上游 SDK 异常可能带 URL 与密钥）
                _upsert_state(db, project_id, branch, status="error",
                              error=sanitize_error(str(e), 2000))
        except Exception:  # noqa: BLE001
            pass
        traceback.print_exc()
        return {"ok": False, "message": "索引构建失败：" + sanitize_error(str(e), 300)}
    finally:
        db.close()


def _run_build_task(project_id: int, branch: str, force: bool,
                    trigger: str = "manual",
                    trigger_user_id: int | None = None) -> None:
    """构建线程主体：持有该分支锁，先在全局闸门排队，轮到后执行构建。"""
    lock = index_lock(project_id, branch)
    try:
        db = SessionLocal()
        try:
            limit = build_concurrency(db)
        finally:
            db.close()
        _build_gate.acquire(limit)
        try:
            build_index(project_id, branch, force,
                        trigger=trigger, trigger_user_id=trigger_user_id)
        finally:
            _build_gate.release()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    finally:
        # 先复位残留的 running 状态、再放锁：持锁期间不可能有同分支新任务
        # 把状态改回 running，避免误杀后继任务
        _ensure_not_running(project_id, branch)
        lock.release()


def _ensure_not_running(project_id: int, branch: str) -> None:
    """线程退出兜底：状态仍是 running 说明某条路径漏写终态，强制复位为 error。

    「排队中/构建中」状态一旦没人认领就会永远卡住（界面显示假进度，
    且同分支再触发会被 start_build 的试锁拒绝），宁可错杀成可重试的 error。
    """
    db = SessionLocal()
    try:
        st = get_state(db, project_id, branch)
        if st and st.status == "running":
            st.status = "error"
            st.error = "构建线程异常退出（未写入结束状态），请重新构建"
            db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    finally:
        db.close()


def start_build(project_id: int, branch: str | None = None,
                force: bool = False,
                trigger: str = "manual",
                trigger_user_id: int | None = None) -> dict:
    """后台线程构建（立即返回）；同分支已有构建或排队任务时拒绝。

    任务先进入全局并发队列（index_build_concurrency 控制，默认 1 = 串行），
    排队期间索引状态即标记为 running（stage=queued），列表页立刻可见并开始轮询。
    trigger / trigger_user_id 仅用于用量台账留痕（触发方式与触发人）。
    """
    db = SessionLocal()
    lock = None
    try:
        project = db.get(Project, project_id)
        if not project:
            return {"ok": False, "message": "项目不存在"}
        branch = branch or project.default_branch
        lock = index_lock(project_id, branch)
        if not lock.acquire(blocking=False):
            return {"ok": False, "message": "该分支已有索引构建在进行中"}
        # 排队期间先置 running（stage=queued），前端触发后立即可见新状态。
        # stats 必须**保留上一轮的 dense_schema**（字段合并而非整行覆写）：
        # 这个标记是 build_index 判定「该分支旧向量能否进复用池」的依据，
        # 覆写成 {"stage":"queued"} 会让每次后台构建都误判「口径变更」，
        # 复用率归零、embedding 全量重复计费（实测两次构建各 28.7 万 token）。
        prev_state = get_state(db, project_id, branch)
        try:
            prev_stats = json.loads(prev_state.stats) if prev_state and prev_state.stats else {}
        except (ValueError, TypeError):
            prev_stats = {}
        _upsert_state(db, project_id, branch, status="running",
                      stats=json.dumps({"stage": "queued",
                                        "dense_schema": prev_stats.get("dense_schema", "")},
                                       ensure_ascii=False))
    finally:
        db.close()
    try:
        threading.Thread(
            target=_run_build_task,
            args=(project_id, branch, force, trigger, trigger_user_id),
            name=f"index-{project_id}-{branch}", daemon=True,
        ).start()
    except Exception:  # noqa: BLE001
        if lock:
            lock.release()
        raise
    return {"ok": True, "message": f"已开始后台构建 {branch} 分支的索引"}


def clear_index(db: Session, project_id: int,
                branch: str | None = None) -> int:
    """清空索引。branch 给定只清该分支；None 清全部分支。返回删除的块数。"""
    q = db.query(CodeChunk).filter_by(project_id=project_id)
    qs = db.query(CodeSymbol).filter_by(project_id=project_id)
    stq = db.query(IndexState).filter_by(project_id=project_id)
    if branch:
        q = q.filter_by(branch=branch)
        qs = qs.filter_by(branch=branch)
        stq = stq.filter_by(branch=branch)
    n = q.delete(synchronize_session=False)
    qs.delete(synchronize_session=False)
    stq.delete(synchronize_session=False)
    db.commit()
    return n


def reset_stale_running(db: Session) -> int:
    """服务启动时调用：把上一进程遗留的「构建中」僵尸状态复位为 error。

    构建线程运行在进程内存中，后端重启即中断，但数据库状态不会自动更新，
    界面会一直显示假进度。已落库的向量按内容哈希在下次构建时复用，不浪费。
    """
    rows = db.query(IndexState).filter(IndexState.status == "running").all()
    for st in rows:
        st.status = "error"
        st.error = "服务重启导致构建中断，已完成进度已保留；请重新构建（会自动复用已有向量）"
    if rows:
        db.commit()
    return len(rows)


def has_chunks(db: Session, project_id: int, branch: str, commit: str) -> bool:
    """该 (项目, 分支, commit) 是否还有索引块。

    用途：会话冻结在旧 commit 后，语义检索必须先确认「这个版本自己有没有索引」。
    正常情况下没有——build_index 重建时会删掉该分支全部旧块（见下方 delete），
    所以通常直接降级；这里只是避免「明明有块却不去用」的误判。
    """
    if not commit:
        return False
    return (
        db.query(CodeChunk.id)
        .filter_by(project_id=project_id, branch=branch, commit=commit)
        .first()
        is not None
    )


def _hits_from_chunks(ordered: list[tuple[int, float]],
                      by_id: dict[int, CodeChunk]) -> list[dict]:
    """把 (chunk_id, score) 序列转成给调用方的 hit 列表（过滤已删块）。"""
    out = []
    for cid, score in ordered:
        c = by_id.get(cid)
        if c is None:  # 向量残留但块已删（理论上 FK 级联会挡住）
            continue
        out.append({
            "file": c.file,
            "line_start": c.line_start,
            "line_end": c.line_end,
            "symbol": c.symbol,
            "kind": c.kind,
            "score": float(score),
            "content": c.content,
        })
    return out


def semantic_search(db: Session, project_id: int, commit: str,
                    es: embedding_service.EmbeddingSettings, query: str,
                    top_k: int = 8, branch: str | None = None,
                    usage_cb=None) -> list[dict]:
    """语义检索：dense 余弦 + 词法 BM25 两路召回，RRF 融合 top-k。

    为什么必须带 branch：
    code_chunks 的主键语义是 (project_id, branch, commit)，只按
    (project_id, commit) 过滤是不够的。当两个分支指向同一个 commit（刚拉分支
    还没提交、或两个分支都被合并到同一提交）时，同一批代码会有两份索引行被
    一起载入，结果是 top-k 里出现重复块、有效结果被同名内容摊薄（top_k=8 实际
    只剩 4 个不同位置）。带上 branch 过滤后，检索严格限定在提问分支的索引上。
    注意：branch 传 None 表示「不限分支」（仅用于排障 / 兼容调用），业务调用
    一律显式传，别再用默认值。

    两路召回：
    - dense：pgvector 可用时走 SQL 余弦（只回传 top-k）；SQLite / 扩展缺失时
      降级为全量 numpy 余弦；
    - sparse：该 scope 全部块的 lexical 稀疏向量现场算 BM25——精确标识符
      （verifyToken / getConfig）靠它捞回来，这是纯 dense 容易稀释的信号。
    两路用 RRF 融合（按名次不按分数，跨通道可比）。老索引没有 lexical 时
    自动退化为纯 dense；系统设置 hybrid_search=0 可一键关掉做 A/B。

    切换 embedding 模型时 dense 两路都会因维度不符报错，需重建索引。
    """
    # 0) 先确认该 scope 有索引块：没有就别白调一次 embedding（原实现同此行为）
    has_any = db.query(CodeChunk.id).filter(
        CodeChunk.project_id == project_id,
        CodeChunk.commit == commit,
    )
    if branch is not None:
        has_any = has_any.filter(CodeChunk.branch == branch)
    if has_any.first() is None:
        return []

    hybrid = hybrid_enabled(db)
    # 融合需要更大的候选池：两路各取 top_k*3，RRF 后再截 top_k。
    # 池子太小会让融合退化成「只重排 dense 头部」，sparse 捞回的新块没机会。
    pool = max(top_k * 3, 15)

    qv = embedding_service.embed_texts(es, [query], usage_cb=usage_cb)[0]

    # 1) dense 召回：优先 pgvector，只回 chunk_id + 得分
    dense_hits = vector_store.search(
        db, project_id=project_id, branch=branch, commit=commit,
        model=es.model, qvec=qv, top_k=pool,
    )
    if not dense_hits and vector_store.available(db):
        # 老库升级 / 半途换镜像：向量表可能为空或不完整。
        # 不在请求里同步回填（2 万块要几十秒，用户会卡住）——起后台线程搬数据，
        # 本次查询继续走下面的 numpy 降级路径，下一次提问就走 pgvector。
        scope_q = db.query(CodeChunk.id).filter(
            CodeChunk.project_id == project_id,
            CodeChunk.commit == commit,
            CodeChunk.model == es.model,
        )
        if branch is not None:
            scope_q = scope_q.filter(CodeChunk.branch == branch)
        if vector_store.count_scope(
            db, project_id=project_id, branch=branch, commit=commit,
            model=es.model,
        ) < scope_q.count():
            started = vector_store.schedule_backfill(
                project_id=project_id, branch=branch, commit=commit,
                model=es.model,
            )
            if started:
                logger.warning(f"[检索] 向量表数据不足，已启动后台回填 "
                               f"(project={project_id} branch={branch})，本次走降级路径")

    if dense_hits:
        dense_rank = dense_hits[:pool]
    else:
        # 2) 降级：SQLite / 扩展缺失 / 向量表为空 —— 全量载入 + numpy 余弦
        q = db.query(CodeChunk).filter(
            CodeChunk.project_id == project_id,
            CodeChunk.commit == commit,
        )
        if branch is not None:
            q = q.filter(CodeChunk.branch == branch)
        # 只取真正带向量的行：embedding 列虽为 NOT NULL，但迁移/人工修补留下的
        # 空二进制（b""）会让 np.frombuffer 得到空数组、np.stack 直接报错；更隐蔽的是
        # 若把这类行留在 rows 里而 mat 少一行，score 就会张冠李戴到相邻代码块上。
        rows = [r for r in q.all() if r.embedding]
        if not rows:
            return []
        if rows and len(rows[0].embedding) // 4 != len(qv):
            raise RuntimeError("索引向量维度与当前 embedding 模型不一致，请重建索引")
        try:
            mat = np.stack([np.frombuffer(r.embedding, dtype=np.float32) for r in rows])
        except ValueError:
            raise RuntimeError("索引向量维度不一致，请重建索引")
        if mat.size == 0 or mat.shape[1] != len(qv):
            raise RuntimeError("索引向量维度与当前 embedding 模型不一致，请重建索引")
        qv_arr = np.asarray(qv, dtype=np.float32)
        mat_n = mat / (np.linalg.norm(mat, axis=1, keepdims=True) + 1e-10)
        q_n = qv_arr / (np.linalg.norm(qv_arr) + 1e-10)
        scores = mat_n @ q_n
        order = np.argsort(-scores)[:pool]
        dense_rank = [(int(rows[i].id), float(scores[i])) for i in order]

    if not hybrid:
        ordered = dense_rank[:top_k]
        by_id = {c.id: c for c in db.query(CodeChunk).filter(
            CodeChunk.id.in_([cid for cid, _ in ordered])).all()}
        return _hits_from_chunks(ordered, by_id)

    # 3) sparse 召回：现场对该 scope 全部 lexical 算 BM25。
    #    pgvector 路径下 dense 只回传 top-k，这里仍要读全量 lexical——它是
    #    小 JSON（每块几十个 token），比 dense 全量向量小两个数量级，可接受。
    lex_q = db.query(CodeChunk.id, CodeChunk.lexical).filter(
        CodeChunk.project_id == project_id,
        CodeChunk.commit == commit,
    )
    if branch is not None:
        lex_q = lex_q.filter(CodeChunk.branch == branch)
    doc_lex = [(int(cid), lexical_service.parse_lexical(raw))
               for cid, raw in lex_q.all()]
    doc_lex = [(cid, vec) for cid, vec in doc_lex if vec]  # 老索引空词法跳过
    sparse_rank = lexical_service.bm25_rank(query, doc_lex, pool) if doc_lex else []

    # 4) RRF 融合。只有一路有结果时不硬凑——保持那一路的原分数语义。
    if sparse_rank:
        fused = lexical_service.rrf_fuse([dense_rank, sparse_rank], top_k=top_k)
        ordered = fused
    else:
        ordered = dense_rank[:top_k]

    by_id = {c.id: c for c in db.query(CodeChunk).filter(
        CodeChunk.id.in_([cid for cid, _ in ordered])).all()}
    return _hits_from_chunks(ordered, by_id)
