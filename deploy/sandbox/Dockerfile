ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
RUN pip install --no-cache-dir mcp==2.3.0
RUN groupadd --gid 10001 sandbox && useradd --uid 10001 --gid sandbox --create-home sandbox
COPY runner.py /opt/hub/runner.py
RUN mkdir /workspace && chown sandbox:sandbox /workspace
USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["python", "-I", "/opt/hub/runner.py"]
