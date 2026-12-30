FROM python:3.12.16-slim

### External arguments ###
ARG PROJECT_DESCRIPTION
ARG PROJECT_NAME
ARG PROJECT_VERSION

### Labels ###
LABEL org.opencontainers.image.source https://github.com/obervinov/${PROJECT_NAME}
LABEL org.opencontainers.image.description ${PROJECT_DESCRIPTION}
LABEL org.opencontainers.image.version ${PROJECT_VERSION}
LABEL org.opencontainers.image.authors github.obervinov@proton.me
LABEL org.opencontainers.image.licenses https://github.com/obervinov/${PROJECT_NAME}/blob/${PROJECT_VERSION}/LICENSE
LABEL org.opencontainers.image.documentation https://github.com/obervinov/${PROJECT_NAME}/blob/${PROJECT_VERSION}/README.md
LABEL org.opencontainers.image.source https://github.com/obervinov/${PROJECT_NAME}/blob/${PROJECT_VERSION}

### Environment variables ###
ENV PIP_NO_CACHE_DIR=off
ENV PIP_DISABLE_PIP_VERSION_CHECK=on
ENV POETRY_VIRTUALENVS_IN_PROJECT=true
ENV POETRY_NO_INTERACTION=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV VENV_PATH=/home/${PROJECT_NAME}/app/.venv
ENV PATH=/home/${PROJECT_NAME}/.local/bin:$VENV_PATH/bin:$PATH


### Preparing user and directories ###
RUN useradd -m -d /home/${PROJECT_NAME} -s /bin/bash ${PROJECT_NAME} && \
    mkdir -p /home/${PROJECT_NAME}/app && \
    mkdir -p /home/${PROJECT_NAME}/tmp && \
    chown -R ${PROJECT_NAME}:${PROJECT_NAME} /home/${PROJECT_NAME}

### Prepare tools and fix vulnerabilities ###
RUN apt-get update && apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends git curl && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

### Switching context ###
USER ${PROJECT_NAME}
WORKDIR /home/${PROJECT_NAME}/app

### Copy source code ###
COPY src/ src/
COPY tests/ tests/
COPY pyproject.toml .
COPY poetry.lock .
COPY README.md ./
COPY LICENSE ./

### Installing poetry and python dependeces ###
RUN curl -sSL https://install.python-poetry.org | python -
# virtualenv keeps its wheel cache in read-only directories, rm cannot delete them without chmod
RUN poetry install --no-directory --no-cache --without=dev && \
    chmod -R u+w /home/${PROJECT_NAME}/.cache && rm -fr /home/${PROJECT_NAME}/.cache
ENV PYTHONPATH=/home/${PROJECT_NAME}/app/src:/home/${PROJECT_NAME}/app/.venv/lib/python3.12/site-packages

### Bot predefined environment variables ###
ENV TELEGRAM_BOT_NAME=${PROJECT_NAME}
ENV TELEGRAM_BOT_VERSION=${PROJECT_VERSION}
ENV MESSAGES_CONFIG=/home/${PROJECT_NAME}/app/src/configs/messages.json
ENV VAULT_NAMESPACE=${PROJECT_NAME}

### Entrypoint ###
CMD [ "python3", "src/bot.py" ]
