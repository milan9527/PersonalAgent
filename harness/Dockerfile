FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 1000 -m assistant && mkdir -p /mnt/session && chown assistant /mnt/session
COPY harness/stock-requirements.txt ./harness/
RUN pip install --no-cache-dir -r harness/stock-requirements.txt
COPY harness/mcp_connections.py harness/stock_skill.py harness/agent.py harness/subagents.py harness/registry.py harness/capabilities.json harness/runtime.py harness/personal.py harness/documents.py harness/projects.py harness/bedrock.py harness/skill_routing.py harness/web.py harness/search.py harness/telemetry.py harness/extensions.py harness/aws-mcp-tools.json harness/calendar-tools.mjs ./harness/
COPY harness/skills ./harness/skills
COPY package.json ./
COPY shared/event.js shared/bedrock_models.py shared/http_json.py ./shared/
ENV BIND_ADDRESS=0.0.0.0 PERSONAL_ASSISTANT_HOME=/mnt/session PYTHONUNBUFFERED=1
USER assistant
EXPOSE 8080
CMD ["opentelemetry-instrument", "python", "-m", "harness.runtime"]
