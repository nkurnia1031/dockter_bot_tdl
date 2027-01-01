FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      tor curl gnupg ca-certificates ffmpeg \
    && curl -fsSLo /usr/share/keyrings/brave-browser-archive-keyring.gpg \
      https://brave-browser-apt-release.s3.brave.com/brave-browser-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/brave-browser-archive-keyring.gpg] https://brave-browser-apt-release.s3.brave.com/ stable main" \
      > /etc/apt/sources.list.d/brave-browser-release.list \
    && apt-get update && apt-get install -y --no-install-recommends brave-browser \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir playwright==1.49.1

WORKDIR /app
COPY tme3bot/web_recorder /app/tme3bot/web_recorder
COPY docker/web-recorder/entrypoint.sh /app/entrypoint.sh
RUN mkdir -p /app/tme3bot && touch /app/tme3bot/__init__.py && chmod +x /app/entrypoint.sh

EXPOSE 8092
CMD ["/app/entrypoint.sh"]
