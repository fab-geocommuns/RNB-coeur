FROM python:3.14.11 as base

WORKDIR /app

RUN apt-get update && \
    apt-get install --yes libgdal-dev && \
    apt-get install --no-install-suggests --no-install-recommends --yes pipx ca-certificates

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    # make pip (including the one used by pipx) verify TLS against the up-to-date system CA store
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    POETRY_VERSION=2.2.1 \
    # by default venv path would be set in /root folder and that would creates permission issues
    POETRY_VIRTUALENVS_PATH="/python_venv" \
    PATH="/root/.local/bin:${PATH}"

RUN pipx install --python=python3 poetry==${POETRY_VERSION}

COPY pyproject.toml poetry.lock ./
RUN poetry env use $(which python3)

# Only needed to regenerate the poetry.lock file in case of conflicts.
# RUN poetry lock

# only install dev dependencies for testing and local development
ARG WITH_DEV_DEPENDENCIES=false
RUN poetry install $(test "$WITH_DEV_DEPENDENCIES" != true && echo "--only=main")

# create a symlink to the virtualenv and use it to set env variables
RUN ln -s $(poetry env info --path) /venv
# nice way to "activate" the virtual env https://pythonspeed.com/articles/activate-virtualenv-dockerfile/
ENV VIRTUAL_ENV=/venv
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

# From Redis Dockerfile: https://github.com/redis/docker-library-redis/blob/master/Dockerfile.template#L12
# -r creates a system user and group. 999 as uid/gid seems to be the default for system users.
# From man:
#   System users will be created with no aging information in /etc/shadow, and their numeric identifiers are choosen
#   in the SYS_UID_MIN-SYS_UID_MAX range, defined in /etc/login.defs, instead of UID_MIN-UID_MAX (and their GID counterparts
#   for the creation of groups).
#   Note that useradd will not create a home directory for such an user, regardless of the default setting in /etc/login.defs
#   (CREATE_HOME). You have to specify the -m options if you want a home directory for a system account to be created.
RUN groupadd -r -g 999 app && \
    useradd -r -g app -u 999 app

COPY --chown=999:999 . /app
RUN mkdir /app/data
# collectstatic writes to /app/static at startup as the app user: create the folder, the repo may not have it.
RUN mkdir -p /app/static
RUN chown 999:999 /app/data /app/static

USER app

FROM base as app_web
ENTRYPOINT ["./entrypoint.sh"]

FROM base as app_worker
