FROM python:3.11-slim
WORKDIR /app

ARG INSTALL_DEV_DEPS=false

RUN apt-get update \
    && apt-get install -y --no-install-recommends supervisor \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/log/supervisor /var/run /etc/supervisor/conf.d

COPY automation-engine/requirements.txt ./requirements.txt
COPY automation-engine/requirements-dev.txt ./requirements-dev.txt
RUN if [ "$INSTALL_DEV_DEPS" = "true" ]; then \
        pip install --no-cache-dir -r ./requirements-dev.txt; \
    else \
        pip install --no-cache-dir -r ./requirements.txt; \
    fi \
    && (find /usr/local -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true) \
    && rm -rf /root/.cache/pip

COPY common /app/common
COPY automation-engine /app

RUN if [ "$INSTALL_DEV_DEPS" != "true" ]; then \
        rm -rf /app/tests /app/requirements-dev.txt \
        && find /app -type d -name 'tests' -exec rm -rf {} + 2>/dev/null || true \
        && find /app -type f -name 'test_*.py' -delete 2>/dev/null || true \
        && find /app -type f -name '*_test.py' -delete 2>/dev/null || true; \
    fi

COPY common/supervisord.conf /etc/supervisor/supervisord.conf
COPY automation-engine/supervisor.conf /etc/supervisor/conf.d/automation-engine.conf

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN useradd --create-home --uid 10001 hydro \
    && chown -R hydro:hydro /app /var/log/supervisor /var/run /etc/supervisor
USER hydro

CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/supervisord.conf", "-n"]
