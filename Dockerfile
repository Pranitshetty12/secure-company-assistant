FROM node:24-slim AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend ./
RUN npm run build

FROM python:3.13-slim
WORKDIR /app/backend
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY backend/sca ./sca
COPY --from=ui /ui/dist /app/frontend/dist
RUN useradd --system --create-home app && mkdir /data && chown app /data
USER app
ENV PYTHONUNBUFFERED=1 SCA_FRONTEND=/app/frontend/dist
CMD ["uvicorn", "--factory", "sca.api:create_app", "--host", "0.0.0.0", "--port", "8000"]
