# Excalibur（CTF-Agent）运行镜像 —— 服务器部署版
# 与 docker/Dockerfile.orig 的差异：
#   1) 使用本地已有的 python:3.11-slim 基础镜像，apt / PyPI / RubyGems 均切换为阿里云镜像；
#   2) 预装常用 CTF 命令行工具：tshark、gdb(+gdb-multiarch/pwndbg)、binwalk、foremost、
#      pwntools、ROPgadget、z3、pycryptodome、sqlmap、ffuf、hashcat、john、steghide、
#      exiftool、zsteg、one_gadget、zbarimg、fcrackzip、pdfcrack、qemu-user 等。

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
    PIP_TRUSTED_HOST=mirrors.aliyun.com \
    DEBIAN_FRONTEND=noninteractive \
    CTF_AGENT_HOME=/app

WORKDIR /app

# 切换 apt 源到阿里云镜像
RUN sed -i 's|http://deb.debian.org|https://mirrors.aliyun.com|g; s|http://security.debian.org|https://mirrors.aliyun.com|g' \
      /etc/apt/sources.list.d/debian.sources

# 基础工具 + 网络侦察（Web/信息收集）
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl wget git dnsutils iputils-ping netcat-openbsd nmap file binutils \
      unzip p7zip-full openssl whois dnsrecon dirb whatweb wafw00f \
 && rm -rf /var/lib/apt/lists/*

# CTF 主力工具：逆向/调试、取证/隐写、密码、Web
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tshark gdb gdb-multiarch libc6-dbg binwalk foremost \
      sqlmap ffuf steghide libimage-exiftool-perl fcrackzip pdfcrack zbar-tools \
      john hashcat qemu-user \
      ruby ruby-dev gcc python3-venv python3-dev \
 && rm -rf /var/lib/apt/lists/*

# Python 侧 CTF 工具：pwntools（含 checksec）、ROPgadget、z3、pycryptodome
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir pwntools ROPgadget z3-solver pycryptodome

# Ruby 侧 CTF 工具：zsteg（PNG/BMP 隐写）、one_gadget（libc 利用），走阿里云 RubyGems 镜像
RUN gem sources --add https://mirrors.aliyun.com/rubygems/ --remove https://rubygems.org/ \
 && gem install --no-document zsteg one_gadget

# pwndbg：GDB 增强（源码与 pt 依赖已内置在构建上下文，去除需要访问 GitHub 的 git 依赖）
ENV PWNDBG_NO_AUTOUPDATE=1
COPY docker/pwndbg.tar.gz /tmp/pwndbg.tar.gz
COPY docker/pt-dump.tar.gz /tmp/pt-dump.tar.gz
RUN mkdir -p /opt/pwndbg /tmp/pt-src \
 && tar -xzf /tmp/pwndbg.tar.gz -C /opt/pwndbg \
 && tar -xzf /tmp/pt-dump.tar.gz -C /tmp/pt-src --strip-components=1 \
 && rm -f /tmp/pwndbg.tar.gz /tmp/pt-dump.tar.gz \
 && /usr/bin/python3 -m venv /opt/pwndbg/.venv \
 && /opt/pwndbg/.venv/bin/pip install --upgrade pip \
 && /opt/pwndbg/.venv/bin/pip install /tmp/pt-src \
 && /opt/pwndbg/.venv/bin/pip install -e /opt/pwndbg \
 && rm -rf /tmp/pt-src \
 && touch /opt/pwndbg/.pwndbg_root \
 && echo "source /opt/pwndbg/gdbinit.py" > /root/.gdbinit \
 && printf '#!/bin/sh\nexport PYTHONHOME="${PYTHONHOME:-/usr/local}"\nexec /usr/bin/gdb "$@"\n' > /usr/local/bin/gdb \
 && printf '#!/bin/sh\nexport PYTHONHOME="${PYTHONHOME:-/usr/local}"\nexec /usr/bin/gdb-multiarch "$@"\n' > /usr/local/bin/gdb-multiarch \
 && chmod +x /usr/local/bin/gdb /usr/local/bin/gdb-multiarch \
 && find /opt/pwndbg -name __pycache__ -type d -prune -exec rm -rf {} +

COPY pyproject.toml README.md /app/
COPY ctfagent /app/ctfagent
COPY agents /app/agents
COPY tools /app/tools
COPY skills /app/skills
COPY web /app/web
COPY config.example.yaml /app/config.example.yaml
COPY run.py /app/run.py

RUN pip install -e .

# 数据与工作区：用卷挂载以保证持久化
RUN mkdir -p /app/data /app/workspace
VOLUME ["/app/data", "/app/workspace"]

EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=3)"

CMD ["python", "-m", "ctfagent.server", "--host", "0.0.0.0", "--port", "8080"]
