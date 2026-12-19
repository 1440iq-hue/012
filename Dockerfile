FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV DATA_DIR=/app/data
ENV DENO_INSTALL=/usr/local
ENV PATH="/usr/local/bin:${PATH}"

# ffmpeg + libopus0 нужны для голоса, curl/unzip/ca-certificates - для установки Deno.
# Deno нужен yt-dlp для JavaScript-проверок YouTube.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip ffmpeg libopus0 \
    && curl -fsSL https://deno.land/install.sh | sh \
    && deno --version \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /app/data

COPY requirements.txt .
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt \
    && python -c "import discord; print('Opus loaded:', discord.opus.is_loaded()); assert discord.opus.is_loaded(), 'libopus did not load'"

COPY . .

CMD ["python", "bot.py"]
