# 产品管理：权限的最小授予单位。
# 普通用户只能看到「已授权」的产品；管理员看到全部并可增删改。
# 删除产品会级联删除其下项目（数据库外键约束），因此接口层先做存在性与权限校验。

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user, require_admin, user_has_product_access
from ..models import (
    Conversation,
    PermissionRequest,
    Product,
    Question,
    QuestionFeedback,
    User,
    UserProduct,
)
from ..schemas import ProductIn, ProductOut

router = APIRouter(prefix="/products", tags=["products"])


@router.get("")
def list_products(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    products = db.query(Product).order_by(Product.name).all()
    out = []
    for p in products:
        d = ProductOut.model_validate(p).model_dump(mode="json")
        d["has_permission"] = user_has_product_access(db, user, p.id)
        d["project_count"] = len(p.projects)
        out.append(d)
    return out


@router.post("", status_code=201)
def create_product(
    body: ProductIn, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    if db.query(Product).filter_by(name=body.name).first():
        raise HTTPException(status_code=400, detail="产品名称已存在")
    product = Product(name=body.name, description=body.description)
    db.add(product)
    db.commit()
    return ProductOut.model_validate(product).model_dump(mode="json")


@router.patch("/{product_id}")
def update_product(
    product_id: int,
    body: ProductIn,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="产品不存在")
    dup = db.query(Product).filter(Product.name == body.name, Product.id != product_id).first()
    if dup:
        raise HTTPException(status_code=400, detail="产品名称已存在")
    product.name = body.name
    product.description = body.description
    db.commit()
    return ProductOut.model_validate(product).model_dump(mode="json")


@router.delete("/{product_id}")
def delete_product(
    product_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="产品不存在")
    if product.projects:
        raise HTTPException(status_code=400, detail="请先删除该产品下的所有项目")
    # 除了授权关系，还要清掉引用该产品的历史申请与提问——外键未开级联时
    # 这些行会变成孤儿，界面上表现为「点进去 404」。
    # SQLite 默认不开外键，以前这些行会被留成孤儿，而 Node 的外键是开的、不清就删不掉。
    # questions 先删（它引用 conversations）。
    # 删库前先收集附件 id：行删掉后就再也查不到 uploads 里的文件了。
    from .attachments import delete_attachments, ids_from_json

    att_ids: list[str] = []
    for (att_raw,) in (
        db.query(Question.attachments).filter_by(product_id=product_id).all()
    ):
        att_ids.extend(ids_from_json(att_raw))
    db.query(UserProduct).filter_by(product_id=product_id).delete()
    db.query(PermissionRequest).filter_by(product_id=product_id).delete()
    # 反馈引用提问，必须赶在删提问之前（PG 立即校验外键，SQLite 默认不校验）
    db.query(QuestionFeedback).filter(
        QuestionFeedback.question_id.in_(
            db.query(Question.id).filter(Question.product_id == product_id)
        )
    ).delete(synchronize_session=False)
    db.query(Question).filter_by(product_id=product_id).delete()
    db.query(Conversation).filter_by(product_id=product_id).delete()
    db.delete(product)
    db.commit()
    delete_attachments(att_ids)
    return {"message": "已删除"}
