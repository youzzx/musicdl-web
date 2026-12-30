# MusicDL Web — Node.js / Express
# 构建: docker build --platform linux/amd64 -t musicdl-web:2.5-node .
FROM node:20-slim

ENV NODE_ENV=production \
    MUSICDL_HOST=0.0.0.0 \
    MUSICDL_PORT=8000 \
    MUSICDL_OUTPUT=/app/downloads \
    MUSICDL_CACHE=/app/.cache \
    MUSICDL_AI_ALLOW_PRIVATE=0

WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund

COPY server.js ./
COPY lib ./lib
COPY public ./public
RUN mkdir -p /app/downloads /app/.cache

VOLUME ["/app/downloads", "/app/.cache"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD node -e "fetch('http://127.0.0.1:8000/api/health').then((r) => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"

CMD ["node", "server.js"]
