## 做了什么

<!-- 一句话说明这次改动解决了什么问题 -->

## 改动范围

- [ ] 后端（`backend/`）
- [ ] 前端（`frontend/`）
- [ ] 部署 / 脚本（`docker-compose.yml`、`scripts/`）
- [ ] 文档

## 自测

```bash
# 后端
cd backend && python scripts/run_all_tests.py

# 前端
cd frontend && npm run build && npx vitest run
```

- [ ] 上述命令本地通过
- [ ] 涉及数据库结构变更时，已加 Alembic 迁移并验证 `alembic upgrade head`
- [ ] 提交中不含密钥、内网地址、真实客户数据

## 关联 issue

<!-- 如 Fixes #123 -->
