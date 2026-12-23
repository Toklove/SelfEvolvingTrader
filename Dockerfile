FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TRADER_HOST=0.0.0.0 \
    TRADER_PORT=8777

WORKDIR /app

COPY requirements.txt pyproject.toml LICENSE README.md ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY sim ./sim
COPY microstructure ./microstructure
COPY web ./web
COPY viz ./viz
COPY knowledge ./knowledge

RUN mkdir -p data episodes episodes_live knowledge/cards knowledge/cards_live \
    && pip install --no-deps -e .

EXPOSE 8777

CMD ["python", "-m", "web.server", "--host", "0.0.0.0", "--port", "8777"]
