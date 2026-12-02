FROM node:20-alpine AS build
WORKDIR /app

# 默认走国内镜像；海外或内网私有源可覆盖：
#   docker compose build --build-arg NPM_REGISTRY=https://registry.npmjs.org frontend
ARG NPM_REGISTRY=https://registry.npmmirror.com

# 带上 lockfile 用 npm ci：版本可复现，且不会因为锁文件缺失悄悄升级依赖。
# （配合 .dockerignore 排除宿主机的 node_modules，避免平台二进制不匹配。）
COPY package.json package-lock.json ./
RUN npm ci --registry=$NPM_REGISTRY
COPY . .
RUN npm run build

FROM nginx:alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
