FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8079 \
    POCKET_MONEY_DB=/data/pocket_money.db \
    POCKET_MONEY_PHOTOS=/data/photos

WORKDIR /app
COPY app.py style.css ./
COPY templates/ templates/

RUN useradd --create-home --uid 10001 pocket \
    && mkdir -p /data \
    && chown -R pocket:pocket /app /data

USER pocket

EXPOSE 8079

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8079')+'/',timeout=4)" || exit 1

CMD ["python3", "app.py"]
