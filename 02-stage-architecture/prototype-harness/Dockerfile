FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app
RUN groupadd --gid 10001 transport && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin transport
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY data/ ./data/
COPY mcp_servers/ ./mcp_servers/
COPY tests/test_solver.py ./tests/
USER 10001:10001
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests"]
