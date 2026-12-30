FROM python:3.12-slim

# 安全说明：容器默认监听 0.0.0.0 以支持端口映射，但服务启动时会打印非本机监听安全警告，
# 并拒绝未鉴权的写操作与实盘模式切换。生产/公网部署请务必设置强随机 TRADER_API_TOKEN
# （客户端通过 Authorization: Bearer <token> 或 X-API-Key: <token> 携带）。
# 仅需本机访问时可改为 --host 127.0.0.1 或设置 TRADER_HOST=127.0.0.1。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TRADER_HOST=0.0.0.0 \
    TRADER_PORT=8777 \
    TRADER_API_TOKEN=""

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
