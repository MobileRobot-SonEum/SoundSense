FROM python:3.12-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libgles2 libegl1 libglib2.0-0t64 tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ADD https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite models/yamnet.tflite
COPY tools tools
RUN useradd -r -m app && chown -R app /app
USER app
# 모델을 못 읽으면 doa.py 는 규칙만으로 조용히 계속 돈다. 그래서 여기서 빌드를 멈춘다.
RUN python -c "import sys; sys.path.insert(0, 'tools'); from cry_detect import _Yamnet; y = _Yamnet('models/yamnet.tflite'); sys.exit(0 if y.ready else 'YAMNet 을 읽지 못했습니다')"
CMD ["python", "-u", "tools/doa.py", "--live", "--no-beacon", "--ws", "8081", "--web", "8080", "--model", "models/yamnet.tflite"]
