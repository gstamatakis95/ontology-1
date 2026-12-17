FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[postgres,claude,mcp,cdc]"
ENV ONTOSVC_DATABASE_URL=sqlite:////data/ontosvc.db
VOLUME /data
EXPOSE 8000
CMD ["ontosvc", "serve", "--host", "0.0.0.0", "--port", "8000"]
