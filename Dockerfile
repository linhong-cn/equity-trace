FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# tzdata 保证日志与报告时间显示为北京时间；字体避免中文图表/打印出现方框。
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata fonts-noto-cjk \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY phase1_quant_pipeline_v2.py research_full.py web_app.py ./
COPY fixtures ./fixtures
RUN mkdir -p .cache

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=3s --start-period=8s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2)"

CMD ["python3", "web_app.py", "--host", "0.0.0.0", "--port", "8765"]
