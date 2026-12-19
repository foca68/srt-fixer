FROM python:3.11-slim
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir flask safetensors numpy huggingface_hub
COPY app.py diac.py /app/
WORKDIR /app
ENV PYTHONPATH=/app MODEL_DIR=/config/model PORT=8766
EXPOSE 8766
CMD ["python", "-u", "/app/app.py"]
