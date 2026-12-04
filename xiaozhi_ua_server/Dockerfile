FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY local_test_server.py /app/local_test_server.py
COPY system_prompt.txt /app/system_prompt.txt
COPY device_settings.json /app/device_settings.json
COPY run.py /app/run.py

CMD ["python3", "-u", "/app/run.py"]
