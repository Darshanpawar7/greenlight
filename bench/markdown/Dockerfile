# Sandbox image for the Python-Markdown replay cases: greenlight-sandbox:1 plus
# Markdown's test dependencies, so its tests can run with no network.
# Markdown itself is not installed: each run copies the code into /work and
# `python -m pytest` imports it from there.
#
#   docker build -t greenlight-sandbox-markdown:1 bench/markdown
FROM greenlight-sandbox:1
USER root
COPY requirements.txt /tmp/markdown-requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
        -r /tmp/markdown-requirements.txt \
 && pip check \
 && rm /tmp/markdown-requirements.txt
USER 1000:1000
WORKDIR /work
