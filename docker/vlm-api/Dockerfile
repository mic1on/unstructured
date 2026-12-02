FROM downloads.unstructured.io/unstructured-io/unstructured-api@sha256:2cb743acbd3db1cc42f73cd76615500c413be11a7abc6a73e079382f7b58a5c4 AS base

FROM base AS wheel
COPY docker/vlm-api/build-requirements.txt /tmp/build-requirements.txt
RUN uv --no-config pip install --python "$HOME/.local/bin/python" --require-hashes --no-deps \
    --only-binary=:all: -r /tmp/build-requirements.txt
COPY --chown=notebook-user pyproject.toml README.md LICENSE.md /tmp/fork/
COPY --chown=notebook-user unstructured /tmp/fork/unstructured
RUN uv --no-config build --no-build-isolation --wheel /tmp/fork --out-dir /tmp/wheel

FROM base
ENV DO_NOT_TRACK=1
LABEL org.opencontainers.image.source="https://github.com/mic1on/unstructured"
COPY docker/vlm-api/runtime-requirements.txt /tmp/runtime-requirements.txt
RUN uv --no-config pip install --python "$HOME/.local/bin/python" --require-hashes --no-deps \
    --only-binary=:all: -r /tmp/runtime-requirements.txt
COPY --from=wheel /tmp/wheel /tmp/wheel
COPY docker/vlm-api/api.patch /tmp/api.patch
RUN git apply --check /tmp/api.patch && git apply /tmp/api.patch && \
    uv --no-config pip install --python "$HOME/.local/bin/python" --no-deps /tmp/wheel/*.whl && \
    python -c "from importlib.metadata import version; from unstructured.__version__ import __version__; from packaging.version import Version; from unstructured.vlm import VLM; from prepline_general.api.app import app; assert Version(version('unstructured')) == Version(__version__); assert 'vlm_enrich' in app.openapi()['components']['schemas']['Body_partition_parameters']['properties']['strategy']['enum']"
