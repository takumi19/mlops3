ARG PYTHON_IMAGE=docker.io/library/python:3.11.14-slim-bookworm
FROM ${PYTHON_IMAGE}
ARG PIP_INDEX_URL=https://pypi.org/simple/
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" -r requirements.txt
COPY config config
COPY tools/fetch_embeddings.py tools/
RUN python tools/fetch_embeddings.py /opt/embeddings
COPY nimbus nimbus
COPY data data
COPY tools tools
COPY tests tests
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
