FROM docker.io/library/python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src src
RUN uv sync --frozen --no-dev --no-editable && useradd --uid 10001 lake && mkdir /lake && chown lake /lake
USER lake
ENV LAKE_FOLDER=/lake PATH=/app/.venv/bin:$PATH
VOLUME /lake
EXPOSE 8080
HEALTHCHECK --start-period=20s CMD python -c "import urllib.request as u; u.urlopen('http://localhost:8080/health', timeout=3)"
# One worker on purpose: a DuckDB file has one owner. Run one box per company.
CMD ["uvicorn", "--factory", "sheetlake.api:make_app", "--host", "0.0.0.0", "--port", "8080"]
