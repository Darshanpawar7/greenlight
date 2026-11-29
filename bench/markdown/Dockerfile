# Sandbox image for the Python-Markdown replay cases: greenlight-sandbox:1 plus
# Markdown's test dependencies, so its tests can run with no network.
# Markdown itself is not installed: each run copies the code into /work and
# `python -m pytest` imports it from there (plus entry-point metadata only, see below).
#
#   docker build -t greenlight-sandbox-markdown:1 bench/markdown
FROM greenlight-sandbox:1
USER root
COPY requirements.txt /tmp/markdown-requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
        -r /tmp/markdown-requirements.txt \
 && pip check \
 && rm /tmp/markdown-requirements.txt
# Markdown looks its built-in extensions up through importlib.metadata entry points
# (Markdown(extensions=['toc'])). Without an installed Markdown that lookup finds nothing.
# This is the entry_points.txt from pyproject.toml plus a METADATA stub, and no code:
# the modules the entries point at are still imported from /work.
COPY entry-points/Markdown-0.dist-info /usr/local/lib/python3.12/site-packages/Markdown-0.dist-info
USER 1000:1000
WORKDIR /work
