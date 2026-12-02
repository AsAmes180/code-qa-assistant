# 大模型配置管理：多套配置、默认标记、连通/视觉测试、Key 掩码。
#
# 权限设计：admin 只读，写操作（增删改/测试）限 super_admin——
# 因为配置里能改 base_url，等于能把代码片段发到任意地址。
# Key 永不回显：列表只返回 api_key_tail（末四位）；编辑时留空表示沿用原 Key。

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..crypto import encrypt_str, key_tail
from ..database import get_db
from ..deps import get_current_user, require_admin, require_super_admin
from ..models import LlmConfig, User
from ..services.llm_service import (
    DEFAULT_THINKING,
    MAX_AGENT_ROUNDS_CAP,
    THINKING_LABELS,
    THINKING_LEVELS,
    get_default_config,
)
from ..schemas import LlmConfigIn, LlmConfigOut, TestResult
from ..services.llm_service import test_llm, test_llm_with_config

router = APIRouter(prefix="/llm-configs", tags=["llm"])


@router.get("")
def list_configs(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    """列表只返回掩码（末 4 位），不解密、不回传任何明文片段。"""
    rows = db.query(LlmConfig).order_by(LlmConfig.id).all()
    return [
        {
            **LlmConfigOut.model_validate(r).model_dump(mode="json"),
            "api_key_masked": ("****" + r.api_key_tail) if r.api_key_tail else "****",
        }
        for r in rows
    ]


# 新增配置：api_key 必填并立即加密入库；is_default=True 时把其它配置的默认标记清掉。
@router.post("", status_code=201)
def create_config(
    body: LlmConfigIn, db: Session = Depends(get_db), _: User = Depends(require_super_admin)
):
    if not body.api_key:
        raise HTTPException(status_code=400, detail="API Key 不能为空")
    if db.query(LlmConfig).filter_by(name=body.name).first():
        raise HTTPException(status_code=400, detail="配置名称已存在")
    cfg = LlmConfig(
        name=body.name,
        base_url=body.base_url.rstrip("/"),
        api_key_enc=encrypt_str(body.api_key),
        api_key_tail=key_tail(body.api_key),
        model=body.model,
        temperature=body.temperature,
        max_tokens=body.max_tokens,
        # 轮数按上限收敛：单条提问的成本随轮次近似平方增长，
        # 配置里填更大值也不生效（误填 100 不会让单条提问跑飞）
        max_agent_rounds=min(body.max_agent_rounds, MAX_AGENT_ROUNDS_CAP),
        timeout=body.timeout,
        is_default=body.is_default,
        vision_support=body.vision_support or "unknown",
    )
    if cfg.is_default:
        db.query(LlmConfig).update({LlmConfig.is_default: False})
    db.add(cfg)
    db.commit()
    return LlmConfigOut.model_validate(cfg).model_dump(mode="json")


@router.patch("/{config_id}")
def update_config(
    config_id: int,
    body: LlmConfigIn,
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
):
    cfg = db.get(LlmConfig, config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")
    cfg.name = body.name
    cfg.base_url = body.base_url.rstrip("/")
    if body.api_key:  # 留空表示不修改
        cfg.api_key_enc = encrypt_str(body.api_key)
        cfg.api_key_tail = key_tail(body.api_key)
    cfg.model = body.model
    cfg.temperature = body.temperature
    cfg.max_tokens = body.max_tokens
    # 同上：入口收敛，保证库里存的就是真正会生效的值
    cfg.max_agent_rounds = min(body.max_agent_rounds, MAX_AGENT_ROUNDS_CAP)
    cfg.timeout = body.timeout
    # 视觉能力：表单显式传了值即为人工覆盖；不传则保留（可能来自探测结果）
    if body.vision_support in ("unknown", "yes", "no"):
        cfg.vision_support = body.vision_support
    if body.is_default:
        db.query(LlmConfig).filter(LlmConfig.id != config_id).update(
            {LlmConfig.is_default: False}
        )
        cfg.is_default = True
    else:
        cfg.is_default = False
    db.commit()
    return LlmConfigOut.model_validate(cfg).model_dump(mode="json")


# 可用模型列表（给提问页的模型下拉）：只返回非敏感字段，普通用户也能读。
@router.get("/available")
def available_models(
    db: Session = Depends(get_db), _: User = Depends(get_current_user),
):
    """提问页的模型候选与思考程度选项（普通用户可读）。

    只暴露 id / 配置名 / 模型名 / 视觉能力，不含 Base URL、Key 等敏感信息；
    is_default 供前端默认选中。思考程度选项由后端下发，避免前后端各写一份。
    """
    default = get_default_config(db)
    rows = db.query(LlmConfig).order_by(LlmConfig.id).all()
    return {
        "items": [
            {
                "id": c.id,
                "name": c.name,
                "model": c.model,
                "vision_support": c.vision_support or "unknown",
                "is_default": bool(default and default.id == c.id),
            }
            for c in rows
        ],
        "thinking_levels": [
            {"value": k, "label": THINKING_LABELS[k]} for k in THINKING_LEVELS
        ],
        # 新建会话的默认档位（不提供「自动」档：不可预期且不省 token）
        "default_thinking": DEFAULT_THINKING,
    }


# 当前默认配置的能力（是否支持图片 / 最大轮数等），前端据此决定是否允许发截图。
@router.get("/capabilities")
def capabilities(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    """当前默认模型的能力提示：普通用户也能看，用于提问页提示"能不能发截图"。

    只暴露模型名与视觉能力，不含 Key / Base URL 等敏感信息。
    """
    cfg = get_default_config(db)
    if not cfg:
        return {"configured": False, "model": "", "vision_support": "unknown"}
    return {
        "configured": True,
        "model": cfg.model,
        "vision_support": cfg.vision_support or "unknown",
    }


@router.post("/test", response_model=TestResult)
def test_config(body: LlmConfigIn, _: User = Depends(require_super_admin)):
    """新增配置时测试：此时密钥尚未入库，需由表单提供。"""
    if not body.api_key:
        raise HTTPException(status_code=400, detail="请先填写 API Key")
    ok, msg, vision, vision_note = test_llm(
        body.base_url, body.api_key, body.model, body.timeout or 30
    )
    return {"ok": ok, "message": msg, "vision": vision, "vision_note": vision_note}


# 用库里已存的 Key 测试：避免编辑时把明文 Key 再传一遍。
# 顺带用一张小红图探测视觉能力，写回 vision_support / vision_note。
@router.post("/{config_id}/test", response_model=TestResult)
def test_existing_config(
    config_id: int, db: Session = Depends(get_db), _: User = Depends(require_super_admin)
):
    """编辑已有配置时测试：直接用库中密钥，明文不经前端。"""
    cfg = db.get(LlmConfig, config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")
    ok, msg, vision, vision_note = test_llm_with_config(cfg)
    # 探测是显式动作，结果直接落库（管理员之后仍可在表单里手动覆盖）
    if ok and vision in ("yes", "no"):
        cfg.vision_support = vision
        cfg.vision_note = vision_note
        db.commit()
    return {"ok": ok, "message": msg, "vision": vision, "vision_note": vision_note}


@router.delete("/{config_id}")
def delete_config(
    config_id: int, db: Session = Depends(get_db), _: User = Depends(require_super_admin)
):
    cfg = db.get(LlmConfig, config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")
    db.delete(cfg)
    db.commit()
    return {"message": "已删除"}
