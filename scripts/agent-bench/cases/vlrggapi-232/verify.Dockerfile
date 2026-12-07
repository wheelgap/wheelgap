FROM python:3.15.0-alpine@sha256:48e36f31b62575b7ce08dc0e05769ac944baf8073b0f96c04bb1b2d1595a91bc AS production
WORKDIR /vlrggapi
ENV UV_PYTHON=/usr/local/bin/python UV_PYTHON_DOWNLOADS=0 UV_LINK_MODE=copy
ADD --checksum=sha256:46647dc16cbb7d6700f762fdd7a67d220abe18570914732bc310adc91308d272 \
    https://github.com/astral-sh/uv/releases/download/0.11.7/uv-aarch64-unknown-linux-musl.tar.gz /tmp/uv.tar.gz
RUN tar -xz -C /bin --strip-components=1 -f /tmp/uv.tar.gz uv-aarch64-unknown-linux-musl/uv \
    && rm /tmp/uv.tar.gz
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
FROM production AS app_tests
# Install only the test tools. The app environment above has to succeed on its own.
RUN uv export --locked --only-group dev --no-hashes --no-emit-project --format requirements-txt > /tmp/constraints.txt \
    && uv pip install --python .venv/bin/python -c /tmp/constraints.txt pytest==9.1.1 pytest-asyncio==1.4.0
COPY api ./api
COPY models ./models
COPY routers ./routers
COPY utils ./utils
COPY main.py pytest.ini ./
COPY tests ./tests
RUN --network=none .venv/bin/python -m pytest -q --junitxml=/tmp/check.xml tests/test_html_parser_helpers.py tests/test_matches_scraper.py \
    && .venv/bin/python -c "from xml.etree import ElementTree as ET; s = ET.parse('/tmp/check.xml').find('testsuite'); assert [int(s.get(k)) for k in ('tests','failures','errors','skipped')] == [13,0,0,0]"
