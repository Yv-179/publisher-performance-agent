FROM python:3.14-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.136.0 uvicorn==0.47.0
COPY mock_api ./mock_api
COPY data ./data
CMD ["uvicorn", "mock_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
