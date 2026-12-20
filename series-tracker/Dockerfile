# Series tracker (PLAN_V3 Session 6): the React UI is built in stage 1 and served by FastAPI.
# Built on the VM by docker compose; works on arm64 (OCI Ampere) and amd64.

# Stage 1: build frontend/dist. Debian-based node (not alpine): the TypeScript 7, rolldown,
# lightningcss and Tailwind oxide native binaries in package-lock.json are the glibc builds.
FROM node:22-slim AS frontend
WORKDIR /src
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: Python runtime
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend/
COPY migrations/ ./migrations/
COPY --from=frontend /src/dist ./frontend/dist

# /data is a bind mount (series-tracker/data on the VM). Compose runs the container as the VM's
# ubuntu user so the files there, and the nightly snapshots backup.sh copies, belong to ubuntu.
RUN mkdir -p /data
USER 1000:1000

EXPOSE 8790
# One worker: the SQLite write lock and the scheduler live in this process.
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8790", "--workers", "1"]
