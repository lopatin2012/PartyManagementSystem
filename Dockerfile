FROM python:3.14-slim

RUN apt-get update && apt-get install -y git && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
# requirements.txt хранится в UTF-16LE; конвертируем в UTF-8 и выкидываем
# Windows-зависимость pywin32 и самоссылочную git-строку `-e git+...`
# (исходники проекта всё равно попадают в образ через `COPY . .`).
RUN iconv -f utf-16le -t utf-8 requirements.txt | grep -v -e 'pywin32' -e 'git+' > requirements_docker.txt
RUN pip install --no-cache-dir -r requirements_docker.txt

COPY . .

# Версия образа. `.git` не попадает в контекст сборки (.dockerignore), поэтому
# setuptools-scm не может определить версию сам — фиксируем 0.0.0, чтобы
# `pip install -e .` прошёл, а затем записываем реальную версию из
# build-аргумента (deploy-скрипт передаёт `git describe`). Произвольная строка
# (например, `abc1234-dirty`) не годится для SETUPTOOLS_SCM_PRETEND_VERSION —
# setuptools-scm требует корректную версию.
ARG SERVICE_VERSION=
ENV SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0
RUN pip install --no-cache-dir -e .
RUN if [ -n "$SERVICE_VERSION" ]; then \
        printf '__version__ = version = "%s"\n' "$SERVICE_VERSION" \
            > config/_version.py; \
    fi

RUN sed -i "s/'HOST': '127.0.0.1'/'HOST': os.getenv('DB_HOST', '127.0.0.1')/" config/settings.py

EXPOSE 8888

CMD ["sh", "-c", "python manage.py makemigrations && python manage.py migrate && python manage.py migrate --database archive && python manage.py collectstatic --noinput && exec python run_all.py"]