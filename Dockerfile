FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ .
COPY LICENSE /usr/share/doc/rinkhals-timelapse/LICENSE
RUN mkdir -p snapshots videos data && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264
EXPOSE 5005
CMD ["python", "app.py"]
