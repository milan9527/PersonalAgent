FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir boto3==1.44.23 'psycopg[binary]==3.3.10' 'caldav==2.2.3' cryptography==46.0.6 defusedxml==0.7.1 awslambdaric==4.2.3 && useradd -u 1000 -m assistant && python -c "import urllib.request; urllib.request.urlretrieve('https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem', '/app/rds-ca.pem')"
COPY backend/api.py backend/routines.py backend/notifications.py backend/identity.py backend/channels.py backend/conversations.py backend/users.py backend/mail.py backend/microsoft.py backend/briefs.py backend/goals.py ./backend/
COPY shared/bedrock_models.py shared/http_json.py ./shared/
ENV BIND_ADDRESS=0.0.0.0 PYTHONUNBUFFERED=1
USER assistant
EXPOSE 8081
CMD ["python", "-m", "backend.api"]
