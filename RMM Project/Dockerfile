FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home rmm \
    && mkdir /app/staticfiles \
    && chown rmm:rmm /app/staticfiles
COPY --chown=rmm:rmm . .
USER rmm
RUN DJANGO_SECRET_KEY=collectstatic-only python manage.py collectstatic --noinput
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "rmm.wsgi:application"]
