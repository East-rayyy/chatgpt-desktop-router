# Build with --build-context desktop=/usr/lib/chatgpt.
FROM ubuntu:22.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 xvfb xauth xdotool wmctrl openbox imagemagick dbus dbus-x11 \
    fonts-dejavu-core ca-certificates xdg-utils xz-utils libasound2 libatk-bridge2.0-0 libcups2 \
    libgbm1 libgl1 libglib2.0-bin libgtk-3-0 libnotify4 libnss3 libssl3 libtss2-esys-3.0.2-0 \
    libtss2-mu0 libtss2-tcti-device0 libusb-1.0-0 libx11-xcb1 libxcb-dri3-0 libxcomposite1 \
    libxdamage1 libxfixes3 libxkbcommon0 libxrandr2 && rm -rf /var/lib/apt/lists/*
COPY --from=desktop / /usr/lib/chatgpt/
RUN useradd --uid 10001 --create-home lab && ldd /usr/lib/chatgpt/ChatGPT > /tmp/desktop-libs && ! grep -q 'not found' /tmp/desktop-libs
COPY smoke.py /opt/lab/smoke.py
USER 10001:10001
ENV HOME=/home/lab
ENTRYPOINT ["dbus-run-session", "--", "xvfb-run", "-a", "-s", "-screen 0 1280x800x24 -nolisten tcp", "/usr/bin/python3", "-I", "-B", "/opt/lab/smoke.py"]
