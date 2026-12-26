FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
# The hashes make sure every package is exactly the one this was tested with.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY bot.py checks.py crash.py faq.py guide.py panel.py pins.py progress.py schedule.py staff.py store.py tickets.py updates.py faq.toml help.toml ./
RUN useradd --system --uid 10001 --no-create-home bot && install -d -m 700 -o bot /data
USER bot
ENV DATA_DIR=/data PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
VOLUME /data
CMD ["python", "bot.py"]
