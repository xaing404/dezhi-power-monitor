FROM python:3.12-slim

# 时区影响静默时段（23:00-07:00），容器内必须固定为北京时间
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 图表中文标签需要 CJK 字体；不装会退化成英文标签（charts.py 有兜底，不会乱码）
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY cli.py ./
COPY dezhi ./dezhi
COPY config.example.yaml ./

RUN mkdir -p /app/.state \
    && useradd --create-home --uid 1000 dezhi \
    && chown -R dezhi:dezhi /app
USER dezhi

# token（DPAPI 密文不可跨系统）与 readings.db 都放在这里，挂载卷持久化
VOLUME ["/app/.state"]

ENTRYPOINT ["python", "cli.py"]
HEALTHCHECK --interval=5m --timeout=15s --start-period=2m --retries=2 CMD ["python", "cli.py", "health"]
CMD ["watch", "--interval", "1800"]
