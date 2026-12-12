# Toolchain for building the Android app: JDK 17, Android SDK, Gradle, and Python 3.12
# (Chaquopy's build-time Python must match the app's Python version, 3.12).
# The sources are NOT baked in: they are mounted at /src when the container runs.
FROM ubuntu:24.04

ARG CMDLINE_TOOLS=11076708
ARG GRADLE_VERSION=8.11.1

ENV DEBIAN_FRONTEND=noninteractive \
    ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    GRADLE_HOME=/opt/gradle \
    GRADLE_USER_HOME=/cache/gradle \
    BUILD_PYTHON=python3.12
ENV PATH=$GRADLE_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$PATH

RUN apt-get update \
 && apt-get install -y --no-install-recommends openjdk-17-jdk-headless python3.12 python3.12-venv \
      unzip curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Gradle (checksum verified against the published SHA-256)
RUN curl -fsSL -o /tmp/gradle.zip https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip \
 && echo "$(curl -fsSL https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip.sha256)  /tmp/gradle.zip" | sha256sum -c - \
 && unzip -q /tmp/gradle.zip -d /opt && mv /opt/gradle-${GRADLE_VERSION} $GRADLE_HOME && rm /tmp/gradle.zip

# Android SDK: command-line tools, platform 35, build-tools 34 (the default of AGP 8.7)
RUN mkdir -p $ANDROID_HOME/cmdline-tools \
 && curl -fsSL -o /tmp/clt.zip https://dl.google.com/android/repository/commandlinetools-linux-${CMDLINE_TOOLS}_latest.zip \
 && unzip -q /tmp/clt.zip -d $ANDROID_HOME/cmdline-tools \
 && mv $ANDROID_HOME/cmdline-tools/cmdline-tools $ANDROID_HOME/cmdline-tools/latest && rm /tmp/clt.zip \
 && yes | sdkmanager --licenses > /dev/null \
 && sdkmanager --install "platforms;android-35" "build-tools;34.0.0" "platform-tools" > /dev/null \
 && chmod -R a+rwX $ANDROID_HOME

WORKDIR /src/android
# The script lives in the mounted sources (strip CR in case of a Windows checkout).
CMD ["bash", "-c", "sed 's/\r$//' /src/android/docker/build.sh > /tmp/build.sh && exec bash /tmp/build.sh"]
