# RuralConnect in one container: the website (Flask) and the Payments & Logistics API (Node)
# run side by side so they can share one SQLite file. Render builds this (see render.yaml).
# Try it locally:  docker build -t ruralconnect . && docker run --rm -p 10000:10000 ruralconnect

FROM node:24-bookworm-slim AS node
WORKDIR /app/node
COPY node/package.json node/package-lock.json ./
RUN npm ci --omit=dev

FROM python:3.14-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY python/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn==26.2.0
COPY --from=node /app/node/node_modules node/node_modules
COPY . .
# Start from a fresh database (seeded from sql/schema.sql), never a copy of someone's local one
RUN rm -f rural_connect.db rural_connect.db-shm rural_connect.db-wal

ENV RURALCONNECT_ENV=production \
    PORT=10000 \
    TZ=Asia/Kolkata \
    PYTHONDONTWRITEBYTECODE=1
EXPOSE 10000
CMD ["python", "python/start.py"]
