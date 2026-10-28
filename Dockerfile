FROM python:3.12-slim@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml /app/
COPY constraints.txt /app/
RUN python -c "import pathlib,tomllib; pathlib.Path('/tmp/requirements.txt').write_text('\n'.join(tomllib.loads(pathlib.Path('pyproject.toml').read_text())['project']['dependencies']))" \
    && pip install --no-cache-dir -c constraints.txt -r /tmp/requirements.txt \
    && useradd --uid 10001 --create-home app && mkdir -p /app/data
COPY src /app/src
RUN pip install --no-cache-dir --no-deps . && chown -R app:app /app
USER 10001
EXPOSE 8000
CMD ["uvicorn","fundamentals.api:create_app","--factory","--host","0.0.0.0","--port","8000","--no-access-log"]
