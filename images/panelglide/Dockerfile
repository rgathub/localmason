# The build image for PanelGlide: what its GitHub checks install on their machines. The entry for the
# server's configuration is in docs/projects.md.
#   docker build -t localmason-panelglide images/panelglide
#
# Nothing here may depend on a user or a home folder: builds run as 64000:64000, which has no entry in
# /etc/passwd, with a read-only root and with HOME=/work/home.
# Base images are named by tag, so a rebuild can get newer ones.
FROM node:24-trixie-slim AS node

FROM python:3.13-slim-trixie
LABEL localmason.image=build
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# RAR support is not free software, so Debian keeps 7zip-rar in a section that is off by default.
# libatomic1 is for Node, whose own image installs it too.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends 7zip 7zip-rar libatomic1 \
 && rm -rf /var/lib/apt/lists/*

# Outside any home folder, where Playwright would put it and the build's user would not find it.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
# Each Playwright version starts only the Chromium made for it, so this is the version and the hashes
# (x86-64, then ARM) of PanelGlide's requirements/dev.txt. Change them together. Only its browser stays:
# the package itself comes with the project's other packages, in a setup command.
RUN echo "playwright==1.66.1 \
      --hash=sha256:e7914239af3b60589b8f6c19ee6fb04a9d65ee094d1be30e7e839f5e71440aa7 \
      --hash=sha256:097918a80904f811c6a7c1f192b6e43c08a9dbd1aa9e9a1c47c0e281659ddc46" > /tmp/playwright.txt \
 && python -m venv /tmp/playwright \
 && /tmp/playwright/bin/pip install --no-cache-dir --no-deps --require-hashes -r /tmp/playwright.txt \
 && /tmp/playwright/bin/python -m playwright install --with-deps chromium \
 && chmod -R a+rX /opt/playwright \
 && rm -rf /tmp/playwright /tmp/playwright.txt /var/lib/apt/lists/*

# A missing tool should fail here, and not in the first build. Rar3 comes from 7zip-rar.
RUN python --version && node --version && npm --version && 7z i | grep Rar3
