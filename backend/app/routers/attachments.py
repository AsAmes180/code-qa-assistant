# 提问截图（附件）上传与读取。
#
# 存储策略：文件落 data/uploads/<随机 id>.<ext>，元数据（id/name/size/mime）随提问存库；
# 读取必须登录（GET /attachments/{id}），不做公开静态目录，避免内网截图被随意访问。
# 安全点：_sniff 按文件头魔数判定真实类型（不信任扩展名与 Content-Type），
# 只放行图片，杜绝「改扩展名上传脚本」。

"""提问截图附件。

设计要点：
- 先调 POST /attachments 上传拿到元数据（id/name/size/mime），再随提问一起提交；
  这样「新建会话」和「追问」两条路径共用同一份上传逻辑，提问接口只存元数据。
- 文件落在 data/uploads/<id>.<ext>，文件名用随机 id，**不保留用户原始文件名**，
  避免路径穿越 / 同名覆盖；扩展名由服务端嗅探出的真实类型决定，不信 Content-Type。
- 读取需要登录：浏览器的 <img src> 带不了 Authorization 头，前端用 axios 拉 blob
  再转 objectURL 展示，图片因此不会因「无鉴权直链」被内网任意人访问。
- 图片只在本轮提问时随消息传给视觉模型，不进入多轮历史（见 analyzer 上下文压缩）。
"""
import json
import re
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from ..config import UPLOADS_DIR
from ..deps import get_current_user
from ..models import User
from ..schemas import AttachmentOut

router = APIRouter(prefix="/attachments", tags=["attachments"])

MAX_BYTES = 6 * 1024 * 1024  # 单张 6MB，够放高清截图
MAX_PER_QUESTION = 3  # 与前端限制保持一致，避免一次塞太多图把 token 打爆

_ID_RE = re.compile(r"^[0-9a-f]{32}$")


# 魔数嗅探：返回 (mime, 扩展名)，非图片返回 None。
def _sniff(data: bytes) -> tuple[str, str] | None:
    """按文件头判断图片类型，返回 (扩展名, MIME)；不是受支持的图片则 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def _path_for(aid: str):
    """按 id 找已落盘文件（扩展名由上传时决定）。"""
    if not _ID_RE.match(aid or ""):
        return None
    for p in UPLOADS_DIR.glob(f"{aid}.*"):
        if p.is_file():
            return p
    return None


def save_upload(data: bytes, mime: str, ext: str) -> str:
    """落盘并返回附件 id（供上传接口与测试复用）。"""
    aid = uuid.uuid4().hex
    (UPLOADS_DIR / f"{aid}.{ext}").write_bytes(data)
    return aid


def delete_attachments(ids: list[str]) -> None:
    """尽力删除附件文件；失败不影响主流程（会话已删，文件残留只是占空间）。"""
    for aid in ids:
        p = _path_for(aid)
        if p:
            try:
                p.unlink()
            except OSError:
                pass


def ids_from_json(raw: str | None) -> list[str]:
    """从提问的 attachments JSON 字段里取出附件 id（容错：坏数据不阻断删除流程）。

    存在的意义：附件元数据只存在 questions.attachments 里，删提问/会话/项目时
    如果不先收集这些 id，upload 目录会永久累积孤儿文件。
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        if isinstance(item, dict):
            aid = str(item.get("id") or "")
            if _ID_RE.match(aid):
                out.append(aid)
    return out


@router.post("", response_model=AttachmentOut, status_code=201)
async def upload_attachment(
    file: UploadFile = File(...), _: User = Depends(get_current_user)
):
    """上传一张截图（png/jpg/webp，≤6MB），返回元数据供提问时引用。"""
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="图片超过 6MB，请压缩后再上传")
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    sniffed = _sniff(data)
    if not sniffed:
        raise HTTPException(status_code=400, detail="只支持 PNG / JPG / WebP 图片")
    ext, mime = sniffed
    aid = save_upload(data, mime, ext)
    return AttachmentOut(
        id=aid, name=(file.filename or f"截图.{ext}")[:120], size=len(data), mime=mime
    )


@router.delete("/{aid}")
def remove_attachment(aid: str, _: User = Depends(get_current_user)):
    """删除尚未随提问提交的截图（用户在输入框里移除缩略图时调用）。"""
    p = _path_for(aid)
    if not p:
        return {"ok": True}  # 已不存在视为删除成功，前端无需区分
    try:
        p.unlink()
    except OSError as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="删除失败") from e
    return {"ok": True}


@router.get("/{aid}")
def read_attachment(aid: str, _: User = Depends(get_current_user)):
    """按 id 读取附件（需登录；前端拉 blob 后转 objectURL 展示）。"""
    p = _path_for(aid)
    if not p:
        raise HTTPException(status_code=404, detail="附件不存在")
    sniffed = _sniff(p.read_bytes()[:16])
    media = sniffed[1] if sniffed else "application/octet-stream"
    return FileResponse(p, media_type=media)
