FROM ghcr.io/home-assistant/base:latest

RUN apk add --no-cache python3 py3-pip

WORKDIR /srv
RUN python3 -m venv /srv/venv

COPY pyproject.toml /srv/app/
COPY src /srv/app/src
RUN /srv/venv/bin/pip install --no-cache-dir /srv/app

COPY run.sh /run.sh
RUN chmod a+x /run.sh
CMD [ "/run.sh" ]
