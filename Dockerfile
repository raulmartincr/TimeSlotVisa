FROM python:3.11-slim

WORKDIR /app

# Install dependencies first (cached layer)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY . .

# Data directory for the SQLite database
RUN mkdir -p /data
ENV DB_PATH=/data/visa_bot.db

EXPOSE 5000

# Default: run web UI + all agents together
CMD ["python", "run.py", "--all"]
