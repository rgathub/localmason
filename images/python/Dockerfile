# A build image for Python 3.11, for projects that are made for that version, such as bookwright.
# docs/projects.md has the entry for the server's configuration.
#   docker build -t localmason-python images/python
#
# The packages of a project, and its tools, come with its setup commands.
# Base images are named by tag, so a rebuild can get newer ones.
FROM python:3.11-slim-trixie
LABEL localmason.image=build
