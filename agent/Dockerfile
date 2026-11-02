FROM python:3.14-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.136.0 uvicorn==0.47.0 httpx==0.28.1 anthropic==2.3.0
COPY agent ./agent
CMD ["uvicorn", "agent.main:app", "--host", "0.0.0.0", "--port", "8001"]
