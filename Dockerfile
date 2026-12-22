FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py faq.py progress.py faq.toml ./
ENV DATA_DIR=/data
VOLUME /data
CMD ["python", "bot.py"]
