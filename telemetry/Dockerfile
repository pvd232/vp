FROM python:3.13-slim
WORKDIR /app
COPY telemetry/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY vp/__init__.py vp/locations.py vp/metadata.py vp/
COPY telemetry/main.py .
CMD ["gunicorn", "--bind", ":8080", "--threads", "8", "main:app"]
