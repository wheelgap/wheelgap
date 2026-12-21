FROM ghcr.io/astral-sh/uv@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928 AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
RUN python -c "import sys; assert sys.version_info[:3] == (3, 15, 2)" && uv --version
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PYTHON=/usr/local/bin/python3.15 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --extra cli --extra latex --locked --no-install-project --no-editable

FROM dependencies AS verify
# The original PDF text tests extract a waving-hand character from the rendered document.
RUN apt-get update && apt-get install -y --no-install-recommends fontconfig fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* && fc-list ':charset=1f44b' | grep -q 'Noto Color Emoji'
COPY . .
RUN uv sync --extra cli --extra latex --locked --no-editable
RUN --network=none .venv/bin/python -m pytest -q --junitxml=/tmp/pytest.xml \
    && .venv/bin/python -c 'import xml.etree.ElementTree as ET; cases = ET.parse("/tmp/pytest.xml").findall(".//testcase"); assert len(cases) == 27 and not any(c.find("skipped") is not None for c in cases), "expected 27 passing original tests"'
