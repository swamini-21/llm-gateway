FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 GATEWAY_DB=/app/data/gateway.db

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY gateway/ gateway/
COPY gateway.yaml .

RUN useradd --create-home gateway && mkdir data && chown gateway data
USER gateway

EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s CMD python -c "import urllib.request as u; u.urlopen('http://localhost:8080/health', timeout=2)"
CMD ["python", "-m", "gateway.serve", "--host", "0.0.0.0"]
