# Third-party notices

LocalMason itself is MIT-licensed, see [LICENSE](LICENSE). This file lists what the server image contains from
others. The exact versions are in `uv.lock`. The image has the licence text of each Python package, in its
`.dist-info` folder under `/opt/localmason/lib/python3.13/site-packages`.

The client installs the packages marked with \* as dependencies, from PyPI.

## Python packages

| Package | Licence |
| --- | --- |
| annotated-doc, annotated-types\*, anyio\*, charset-normalizer, fastapi, h11\*, pydantic\*, pydantic-core\*, typing-inspection\*, urllib3 | MIT |
| click, httpcore\*, httpx\*, idna\*, starlette, uvicorn, websockets\* | BSD-3-Clause |
| docker, opentelemetry-api, python-multipart, requests | Apache-2.0 |
| certifi\* | MPL-2.0 |
| typing-extensions\* | PSF-2.0 |

## The system

The image is built on the official [Python image](https://hub.docker.com/_/python) for Alpine Linux. Python is
under the [PSF licence](https://docs.python.org/3/license.html).

Alpine's packages have their own licences. Among them are Git (GPL-2.0-only), BusyBox (GPL-2.0-only) and musl
(MIT). `apk info --license NAME` prints the licence of an installed package, and the sources are at
[Alpine's package repository](https://gitlab.alpinelinux.org/alpine/aports).

## Build images

`images/` has only Dockerfiles. These images are not published. Who builds one downloads its contents from their
makers, under their licences.
